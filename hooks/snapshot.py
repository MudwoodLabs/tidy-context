#!/usr/bin/env python3
"""fhc undo snapshots: record the working tree at the start and end of every turn.

Registered as a Claude Code hook for UserPromptSubmit (kind "start") and Stop
(kind "end"). The tree is committed into a PRIVATE bare git repository kept
outside the project (see Store), using GIT_DIR + GIT_WORK_TREE + a private
index. The project's own .git, index, stash and branches are never touched.

The hook never fails and never writes to stdout: any error is appended to
<store>/fhc-snapshot.log and the process exits 0.

Env:
  FHC_SNAPSHOT=0            disable (fhc registers this hook only when FHC_SNAPSHOT=1)
  FHC_SNAPSHOT_MAX_MB=5     skip files larger than this
  FHC_SNAPSHOT_KEEP=100     snapshots kept (2 per turn)
  FHC_SNAPSHOT_MAX_STORE_MB=2048  drop oldest snapshots when the store is bigger
  FHC_SNAPSHOT_MAX_FILES=100000   give up on trees with more candidate files
  FHC_SNAPSHOT_DIR          store base (default $XDG_STATE_HOME/fhc/snapshots)
  FHC_PROJECT_DIR           project root override (default: git toplevel of cwd)
  FHC_SNAPSHOT_TIMEOUT=50   overall seconds before the hook gives up
  FHC_SNAPSHOT_BATCH_FILES=2000  files hashed per `git add` (progress is saved per batch)
  FHC_SNAPSHOT_MAX_TIMEOUTS=3  consecutive timeouts before snapshots are turned
                            off for the root (`fhc-undo enable` turns them back on)

Each snapshot commit carries a metadata line (``fhc-meta: {json}``) with the
paths that exist but were not recorded (``skipped``: oversized or special
files; ``ignored``: ignored files and directories) and the exact permission
bits of recorded files, so fhc-undo can avoid touching what it cannot restore.
The store hashes raw bytes: its info/attributes switches off every filter and
line-ending conversion the project's .gitattributes or the user's config asks for.
"""
import fcntl
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import time

DEFAULT_EXCLUDES = [
    "node_modules/", ".venv/", "venv/", "__pycache__/", ".mypy_cache/",
    ".pytest_cache/", ".ruff_cache/", ".tox/", ".gradle/", ".next/",
    ".DS_Store", "*.pyc",
]
EVENT_KIND = {"UserPromptSubmit": "start", "Stop": "end"}
# Highest-precedence attributes for the store: record raw bytes, whatever the
# project's .gitattributes or the user's global config say (git-lfs and other
# clean filters, autocrlf/eol, ident, working-tree-encoding).
STORE_ATTRIBUTES = "* -filter -text -eol -ident -working-tree-encoding\n"
META_MAX_IGNORED = 20000
BATCH_BYTES = 32 * 1024 * 1024
BATCH_FILES = 2000


class SnapshotTimeout(TimeoutError):
    pass


def env_num(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def state_base():
    d = os.environ.get("FHC_SNAPSHOT_DIR")
    if d:
        return d
    xdg = os.environ.get("XDG_STATE_HOME")
    if not xdg or not os.path.isabs(xdg):
        xdg = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(xdg, "fhc", "snapshots")


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def project_root(cwd):
    override = os.environ.get("FHC_PROJECT_DIR")
    if override:
        return os.path.realpath(override)
    cwd = os.path.realpath(cwd)
    try:
        out = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=10,
                             env=clean_env()).stdout.strip()
        if out:
            return os.path.realpath(out)
    except Exception:
        pass
    return cwd


def store_dir_for(root, base=None):
    h = hashlib.sha1(root.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return os.path.join(base or state_base(), h)


def _split0(b):
    return [p for p in b.split(b"\0") if p]


class Store:
    def __init__(self, root, base=None):
        self.root = root
        self.dir = store_dir_for(root, base)
        self.gitdir = os.path.join(self.dir, "git")
        self.index = os.path.join(self.dir, "index")
        self.logfile = os.path.join(self.dir, "fhc-snapshot.log")
        self.disabled_file = os.path.join(self.dir, "disabled")
        self.timeouts_file = os.path.join(self.dir, "timeouts")

    def exists(self):
        return os.path.isdir(self.gitdir)

    # -- plumbing ---------------------------------------------------------
    def git(self, *args, input=None, index=None, check=True):
        env = clean_env()
        env.update({
            "GIT_DIR": self.gitdir, "GIT_WORK_TREE": self.root,
            "GIT_INDEX_FILE": index or self.index,
            "GIT_LITERAL_PATHSPECS": "1", "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "fhc-snapshot", "GIT_AUTHOR_EMAIL": "fhc@localhost",
            "GIT_COMMITTER_NAME": "fhc-snapshot", "GIT_COMMITTER_EMAIL": "fhc@localhost",
        })
        r = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
             "-c", "core.quotepath=off", *args],
            cwd=self.root, env=env, input=input, capture_output=True, timeout=120)
        if check and r.returncode != 0:
            raise RuntimeError("git %s failed: %s" % (" ".join(args[:2]),
                               r.stderr.decode("utf-8", "replace").strip()[:500]))
        if r.returncode != 0 and r.stderr:
            self.log("git %s: %s" % (args[0], r.stderr.decode("utf-8", "replace").strip()[:300]))
        return r.stdout

    def log(self, msg):
        try:
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            try:
                if os.path.getsize(self.logfile) > 256 * 1024:
                    with open(self.logfile, "rb") as f:
                        f.seek(-64 * 1024, 2)
                        tail = f.read()
                    with open(self.logfile, "wb") as f:
                        f.write(tail)
            except OSError:
                pass
            with open(self.logfile, "a") as f:
                f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        except Exception:
            pass

    def init(self):
        if self.exists():
            return
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        subprocess.run(["git", "init", "--bare", "-q", self.gitdir], check=True,
                       capture_output=True, env=clean_env(), timeout=60)
        for k, v in (("core.bare", "false"), ("core.logAllRefUpdates", "false"),
                     ("gc.auto", "0"), ("core.autocrlf", "false"),
                     ("core.safecrlf", "false"), ("core.fileMode", "true"),
                     ("core.symlinks", "true")):
            subprocess.run(["git", "--git-dir", self.gitdir, "config", k, v],
                           check=True, capture_output=True, env=clean_env())
        with open(os.path.join(self.dir, "project"), "w") as f:
            f.write(self.root + "\n")

    def ensure_attributes(self):
        """Pin raw-bytes attributes; an index hashed under other attributes is dropped."""
        d = os.path.join(self.gitdir, "info")
        path = os.path.join(d, "attributes")
        try:
            with open(path) as f:
                if f.read() == STORE_ATTRIBUTES:
                    return
        except OSError:
            pass
        os.makedirs(d, exist_ok=True)
        with open(path, "w") as f:
            f.write(STORE_ATTRIBUTES)
        try:
            os.unlink(self.index)   # its stat cache may hold filtered blobs
        except OSError:
            pass

    # -- on/off state -----------------------------------------------------
    def disabled(self):
        """None, or {"time": ..., "reason": ...} when snapshots are off for this root."""
        try:
            with open(self.disabled_file) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {"reason": str(d)}
        except FileNotFoundError:
            return None
        except Exception:
            return {"reason": "unreadable %s" % self.disabled_file}

    def enable(self):
        for p in (self.disabled_file, self.timeouts_file):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass

    def record_timeout(self, timeout):
        """Count a timed-out attempt; turn snapshots off after too many in a row."""
        try:
            n = int(open(self.timeouts_file).read().strip() or 0) + 1
        except Exception:
            n = 1
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        with open(self.timeouts_file, "w") as f:
            f.write(str(n))
        limit = max(1, int(env_num("FHC_SNAPSHOT_MAX_TIMEOUTS", 3)))
        self.log("snapshot timed out (%d in a row, limit %d); files hashed so far are kept "
                 "for the next attempt" % (n, limit))
        if n >= limit:
            reason = ("%d snapshot attempts in a row timed out (FHC_SNAPSHOT_TIMEOUT=%gs); "
                      "the tree is too large to snapshot in time" % (n, timeout))
            with open(self.disabled_file, "w") as f:
                json.dump({"time": int(time.time()), "reason": reason}, f)
            self.log("snapshots turned off for this root: " + reason)

    def record_success(self):
        try:
            os.unlink(self.timeouts_file)
        except FileNotFoundError:
            pass

    class _Lock:
        def __init__(self, path, wait):
            self.path, self.wait = path, wait

        def __enter__(self):
            self.f = open(self.path, "a")
            end = time.time() + self.wait
            while True:
                try:
                    fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except OSError:
                    if time.time() > end:
                        raise RuntimeError("store busy")
                    time.sleep(0.2)

        def __exit__(self, *a):
            self.f.close()

    def lock(self, wait=20):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        return Store._Lock(os.path.join(self.dir, "lock"), wait)

    # -- tree building ----------------------------------------------------
    def write_excludes(self):
        lines = list(DEFAULT_EXCLUDES)
        try:
            p = subprocess.run(["git", "-C", self.root, "rev-parse", "--git-path", "info/exclude"],
                               capture_output=True, text=True, timeout=10, env=clean_env())
            path = p.stdout.strip()
            if p.returncode == 0 and path:
                if not os.path.isabs(path):
                    path = os.path.join(self.root, path)
                with open(path, errors="replace") as f:
                    lines += [l.rstrip("\n") for l in f if l.strip()]
        except Exception:
            pass
        d = os.path.join(self.gitdir, "info")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "exclude"), "w") as f:
            f.write("\n".join(lines) + "\n")

    def build_tree(self, index=None, deadline=None):
        """Stage the working tree into `index`; return (tree sha, meta dict).

        Files are added in batches, each of which writes the index, so work done
        before a timeout is kept and the next attempt only hashes the rest.
        """
        cap = int(env_num("FHC_SNAPSHOT_MAX_MB", 5) * 1024 * 1024)
        max_files = int(env_num("FHC_SNAPSHOT_MAX_FILES", 100000))
        self.write_excludes()
        self.ensure_attributes()
        lk = os.path.join(self.gitdir, "index.lock")
        for stale in (lk, (index or self.index) + ".lock"):
            try:
                os.unlink(stale)   # we hold the store lock, so any lock file is stale
            except OSError:
                pass
        others = _split0(self.git("ls-files", "-z", "-o", "--exclude-standard", index=index))
        modified = _split0(self.git("ls-files", "-z", "-m", index=index))
        if len(others) + len(modified) > max_files:
            raise RuntimeError("too many changed/new files (%d)" % (len(others) + len(modified)))
        root_b = os.fsencode(self.root)
        add, remove, skipped = [], [], []

        real_dirs = {b"": True}

        def under_real_dirs(rel):
            """False when a leading component is a symlink (or not a directory)."""
            d = os.path.dirname(rel)
            if d not in real_dirs:
                try:
                    ok = under_real_dirs(d) and stat.S_ISDIR(os.lstat(os.path.join(root_b, d)).st_mode)
                except OSError:
                    ok = False
                real_dirs[d] = ok
            return real_dirs[d]

        def classify(rel, tracked):
            if rel.endswith(b"/"):          # nested repository
                return
            try:
                if not under_real_dirs(rel):
                    raise FileNotFoundError(rel)   # behind a symlinked directory: gone from the tree
                st = os.lstat(os.path.join(root_b, rel))
            except OSError:
                if tracked:
                    remove.append(rel)
                return
            if stat.S_ISLNK(st.st_mode) or (stat.S_ISREG(st.st_mode) and st.st_size <= cap):
                add.append((rel, st.st_size))
                return
            if not stat.S_ISDIR(st.st_mode):
                skipped.append(os.fsdecode(rel))   # oversized or special file: exists, not recorded
            if tracked:
                remove.append(rel)          # grew past the cap, became a dir/special file

        for rel in others:
            classify(rel, False)
        for rel in modified:
            classify(rel, True)
        if remove:
            self.git("update-index", "--force-remove", "-z", "--stdin",
                     input=b"\0".join(remove) + b"\0", index=index, check=False)
        batch, size = [], 0
        batch_files = max(1, int(env_num("FHC_SNAPSHOT_BATCH_FILES", BATCH_FILES)))
        # with a deadline, start small and size each batch to what fits in the time
        # left at the measured hashing rate, so every attempt saves some progress
        limit = BATCH_BYTES if deadline is None else BATCH_BYTES // 8
        for i, (rel, sz) in enumerate(add):
            batch.append(rel)
            size += sz
            if size >= limit or len(batch) >= batch_files or i == len(add) - 1:
                now = time.time()
                if deadline is not None and now > deadline and i + 1 > len(batch):
                    raise SnapshotTimeout("out of time with %d of %d files left to hash"
                                          % (len(add) - i - 1 + len(batch), len(add)))
                self.git("add", "--ignore-errors", "--pathspec-from-file=-", "--pathspec-file-nul",
                         input=b"\0".join(batch) + b"\0", index=index, check=False)
                if deadline is not None:
                    took = max(time.time() - now, 1e-3)
                    left = deadline - time.time()
                    limit = int(min(BATCH_BYTES, max(256 * 1024, size / took * left * 0.5)))
                batch, size = [], 0
        tree = self.git("write-tree", index=index).decode().strip()
        meta = {"v": 1, "skipped": sorted(skipped)}
        ign = [os.fsdecode(p) for p in _split0(self.git(
            "ls-files", "-z", "-o", "-i", "--exclude-standard", "--directory", index=index))]
        if len(ign) > META_MAX_IGNORED:
            meta["ignored_overflow"] = True
        else:
            meta["ignored"] = ign
        # recorded files that the ignore rules now match (e.g. .gitignore edited): restore leaves them alone
        meta["ignored_tracked"] = [os.fsdecode(p) for p in _split0(self.git(
            "ls-files", "-z", "-c", "-i", "--exclude-standard", index=index))][:META_MAX_IGNORED]
        meta.update(self.file_modes(index))
        return tree, meta

    def file_modes(self, index=None):
        """Exact permission bits of recorded files: umask defaults plus exceptions."""
        um = os.umask(0)
        os.umask(um)
        default = {"100644": 0o666 & ~um, "100755": 0o777 & ~um}
        modes = {}
        root_b = os.fsencode(self.root)
        for ent in _split0(self.git("ls-files", "-z", "-s", index=index)):
            meta, _, rel = ent.partition(b"\t")
            gm = meta[:6].decode()
            if gm not in default:
                continue
            try:
                perm = stat.S_IMODE(os.lstat(os.path.join(root_b, rel)).st_mode)
            except OSError:
                continue
            if perm != default[gm]:
                modes[os.fsdecode(rel)] = perm
        return {"mode_default": {k: v for k, v in default.items()}, "modes": modes}

    def current_tree(self):
        """(tree, meta) of the working tree right now, without recording a snapshot."""
        tmp = self.index + ".tmp"
        try:
            if os.path.exists(self.index):
                with open(self.index, "rb") as s, open(tmp, "wb") as d:
                    d.write(s.read())
            elif os.path.exists(tmp):
                os.unlink(tmp)
            return self.build_tree(index=tmp)
        finally:
            for p in (tmp, tmp + ".lock"):
                try:
                    os.unlink(p)
                except OSError:
                    pass

    def snapshot(self, session, kind, deadline=None):
        """Record a snapshot; returns (tree, commit sha, meta)."""
        tree, meta = self.build_tree(deadline=deadline)
        iso = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        sess = "".join(c if c.isalnum() or c in "-_." else "_" for c in (session or "unknown"))[:80]
        subject = "fhc %s %s %s" % (kind, sess, iso)
        msg = subject + "\n\nsession: %s\nkind: %s\ntime: %s\nroot: %s\nfhc-meta: %s\n" % (
            sess, kind, iso, self.root, json.dumps(meta, sort_keys=True))
        sha = self.git("commit-tree", tree, "-F", "-", input=msg.encode("utf-8", "surrogateescape")
                       ).decode().strip()
        self.git("update-ref", "refs/snap/%020d" % time.time_ns(), sha)
        return tree, sha, meta

    def meta(self, commit):
        """The fhc-meta dict of a snapshot commit, or None (snapshots made before it existed)."""
        try:
            body = self.git("cat-file", "commit", commit).decode("utf-8", "surrogateescape")
        except Exception:
            return None
        for line in body.splitlines():
            if line.startswith("fhc-meta: "):
                try:
                    m = json.loads(line[len("fhc-meta: "):])
                    return m if isinstance(m, dict) else None
                except ValueError:
                    return None
        return None

    # -- reading ----------------------------------------------------------
    def snapshots(self):
        """All snapshots, oldest first: dicts ref, commit, tree, time, kind, session."""
        if not self.exists():
            return []
        out = self.git("for-each-ref", "--sort=refname", "--format=%(refname)%09%(objectname)%09%(tree)%09%(committerdate:unix)%09%(contents:subject)", "refs/snap").decode("utf-8", "replace")
        res = []
        for line in out.splitlines():
            parts = line.split("\t", 4)
            if len(parts) < 5:
                continue
            f = parts[4].split(" ")
            if len(f) < 3 or f[0] != "fhc":
                continue
            res.append({"ref": parts[0], "commit": parts[1], "tree": parts[2],
                        "time": int(parts[3] or 0), "kind": f[1], "session": f[2]})
        return res

    def diff_names(self, a, b):
        """[(status, path)] between trees a and b (a may be None = empty tree)."""
        if a is None:
            a = self.git("hash-object", "-t", "tree", "--stdin", input=b"").decode().strip()
        out = _split0(self.git("diff-tree", "-r", "--no-renames", "--name-status", "-z", a, b))
        res = []
        for i in range(0, len(out) - 1, 2):
            res.append((out[i].decode(), os.fsdecode(out[i + 1])))
        return res

    # -- retention --------------------------------------------------------
    def prune(self, gc):
        keep = max(2, int(env_num("FHC_SNAPSHOT_KEEP", 100)))
        refs = [s["ref"] for s in self.snapshots()]
        dropped = 0
        for ref in refs[:-keep]:
            self.git("update-ref", "-d", ref)
            dropped += 1
        cnt = os.path.join(self.dir, "count")
        try:
            n = int(open(cnt).read().strip() or 0) + 1
        except Exception:
            n = 1
        with open(cnt, "w") as f:
            f.write(str(n))
        if dropped or (gc and n % 20 == 0):
            self.git("gc", "--quiet", "--prune=now", check=False)
        limit = env_num("FHC_SNAPSHOT_MAX_STORE_MB", 2048) * 1024 * 1024
        for _ in range(6):
            if dir_size(self.gitdir) <= limit:
                break
            refs = [s["ref"] for s in self.snapshots()]
            if len(refs) <= 4:
                break
            for ref in refs[:len(refs) // 2]:
                self.git("update-ref", "-d", ref)
            self.git("gc", "--quiet", "--prune=now", check=False)


def dir_size(path):
    total = 0
    for dp, _, fns in os.walk(path):
        for fn in fns:
            try:
                total += os.lstat(os.path.join(dp, fn)).st_size
            except OSError:
                pass
    return total


def run(data, kind_override=None, timeout=None):
    t0 = time.time()
    timeout = timeout or env_num("FHC_SNAPSHOT_TIMEOUT", 50)
    # stop hashing a little before the hard alarm so the index is never cut mid-write
    deadline = t0 + (timeout * 0.8 if timeout <= 15 else timeout - 3)
    if os.environ.get("FHC_SNAPSHOT", "1") in ("0", "false", "no", "off"):
        return
    kind = kind_override or EVENT_KIND.get(data.get("hook_event_name"))
    if not kind:
        return
    cwd = data.get("cwd") or os.getcwd()
    root = project_root(cwd)
    home = os.path.realpath(os.path.expanduser("~"))
    store = Store(root)
    if root in (home, "/", os.path.dirname(home)) or not os.path.isdir(root):
        store.log("refusing to snapshot %r" % root)
        return
    if store.disabled():
        return
    store.init()
    with store.lock():
        try:
            store.snapshot(data.get("session_id"), kind, deadline=deadline)
        except TimeoutError:
            store.record_timeout(timeout)
            raise
        store.record_success()
        store.prune(gc=(kind == "end"))


def main(argv):
    store_for_log = None
    try:
        signal.signal(signal.SIGALRM, lambda *a: (_ for _ in ()).throw(TimeoutError("hook timeout")))
        timeout = max(0.1, env_num("FHC_SNAPSHOT_TIMEOUT", 50))
        signal.setitimer(signal.ITIMER_REAL, timeout)
        data = {}
        if not sys.stdin.isatty():
            try:
                data = json.loads(sys.stdin.read() or "{}")
            except ValueError:
                data = {}
        if not isinstance(data, dict):
            data = {}
        override = argv[1] if len(argv) > 1 and argv[1] in ("start", "end") else None
        try:
            store_for_log = Store(project_root(data.get("cwd") or os.getcwd()))
        except Exception:
            pass
        run(data, override, timeout)
    except BaseException as e:   # never fail the session
        try:
            msg = "%s: %s" % (type(e).__name__, e)
            if store_for_log:
                store_for_log.log(msg)
            else:
                os.makedirs(state_base(), exist_ok=True)
                with open(os.path.join(state_base(), "fhc-snapshot.log"), "a") as f:
                    f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        except BaseException:
            pass
    return 0


if __name__ == "__main__":
    try:
        main(sys.argv)
    finally:
        os._exit(0)
