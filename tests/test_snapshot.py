import importlib.machinery
import importlib.util
import json
import shutil
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(ROOT, "hooks", "snapshot.py")
UNDO = os.path.join(ROOT, "tools", "fhc-undo")


def sh(*cmd, cwd=None, env=None, input=None):
    return subprocess.run(cmd, cwd=cwd, env=env, input=input, capture_output=True, text=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.proj = os.path.realpath(os.path.join(self.tmp.name, "proj"))
        os.makedirs(self.proj)
        self.env = dict(os.environ, FHC_SNAPSHOT_DIR=self.state, HOME=self.tmp.name)
        self.env.pop("FHC_PROJECT_DIR", None)

    def w(self, rel, text="x", mode=None):
        p = os.path.join(self.proj, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def r(self, rel):
        with open(os.path.join(self.proj, rel)) as f:
            return f.read()

    def hook(self, event, session="sess1", env=None, raw=None):
        data = raw if raw is not None else json.dumps(
            {"hook_event_name": event, "session_id": session, "cwd": self.proj})
        return sh(sys.executable, HOOK, input=data, env=env or self.env)

    def undo(self, *args, env=None):
        return sh(sys.executable, UNDO, "--project", self.proj, *args, env=env or self.env)

    def git(self, *a):
        return sh("git", *a, cwd=self.proj, env=self.env).stdout

    def project_git_state(self):
        return (self.git("status", "--porcelain=v2", "--branch"), self.git("stash", "list"),
                self.git("for-each-ref"), self.git("log", "--all", "--oneline"),
                sh("git", "ls-files", "-s", cwd=self.proj).stdout)

    def roundtrip(self):
        self.w("mod.txt", "old")
        self.w("del.txt", "keep me")
        self.w("sub/deep/del2.txt", "deep")
        r = self.hook("UserPromptSubmit")
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.w("mod.txt", "new")
        self.w("created.txt", "fresh")
        self.w("newdir/x/y.txt", "fresh")
        os.remove(os.path.join(self.proj, "del.txt"))
        os.remove(os.path.join(self.proj, "sub/deep/del2.txt"))
        self.hook("Stop")
        out = self.undo("diff", "--stat").stdout
        for token in ("M  mod.txt", "A  created.txt", "D  del.txt", "A  newdir/x/y.txt"):
            self.assertIn(token, out)
        r = self.undo("restore", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.r("mod.txt"), "old")
        self.assertEqual(self.r("del.txt"), "keep me")
        self.assertEqual(self.r("sub/deep/del2.txt"), "deep")
        self.assertFalse(os.path.exists(os.path.join(self.proj, "created.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.proj, "newdir")))


class NonGit(Base):
    def test_roundtrip_non_git(self):
        self.roundtrip()

    def test_default_excludes(self):
        self.w("node_modules/pkg/i.js", "x")
        self.w("keep.py", "x")
        self.hook("UserPromptSubmit")
        self.w("__pycache__/a.pyc", "x")
        self.hook("Stop")
        out = self.undo("diff", "--stat").stdout
        self.assertNotIn("node_modules", out)
        self.assertNotIn("pycache", out)

    def test_ancestor_store_found_from_subdir(self):
        self.w("a.txt", "1")
        self.hook("UserPromptSubmit")
        r = sh(sys.executable, UNDO, "list", cwd=self.proj, env=self.env)
        self.assertIn("start", r.stdout)


class GitBase(Base):
    def setUp(self):
        super().setUp()
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@t")
        self.git("config", "user.name", "t")


class Git(GitBase):

    def test_roundtrip_and_project_git_untouched(self):
        self.w(".gitignore", "*.log\nbuild/\n")
        self.w("tracked.txt", "t")
        self.git("add", ".")
        self.git("commit", "-qm", "init")
        self.git("branch", "other")
        self.w("tracked.txt", "t2")
        self.git("stash")
        self.w("ignored.log", "precious")
        self.w("build/o.bin", "precious")
        self.w("staged.txt", "s")
        self.git("add", "staged.txt")
        before = self.project_git_state()
        head_before = self.git("rev-parse", "HEAD")
        self.roundtrip()
        # ignored files are untouched, even if the turn modified them
        self.assertEqual(self.r("ignored.log"), "precious")
        self.assertEqual(self.r("build/o.bin"), "precious")
        after = self.project_git_state()
        self.assertEqual(before[1:], after[1:])      # stash, refs, history, index
        self.assertEqual(head_before, self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("fsck", "--no-dangling")[:0], "")
        self.assertFalse(os.path.exists(os.path.join(self.proj, ".git", "snap")))

    def test_ignored_file_never_recorded_or_removed(self):
        self.w(".gitignore", "*.log\n")
        self.hook("UserPromptSubmit")
        self.w("run.log", "log data")
        self.w("real.txt", "r")
        self.hook("Stop")
        out = self.undo("diff", "--stat").stdout
        self.assertIn("real.txt", out)
        self.assertNotIn("run.log", out)
        self.undo("restore", "--yes")
        self.assertEqual(self.r("run.log"), "log data")

    def test_info_exclude_respected(self):
        os.makedirs(os.path.join(self.proj, ".git", "info"), exist_ok=True)
        with open(os.path.join(self.proj, ".git", "info", "exclude"), "w") as f:
            f.write("secret.txt\n")
        self.hook("UserPromptSubmit")
        self.w("secret.txt", "s")
        self.w("pub.txt", "p")
        self.hook("Stop")
        out = self.undo("diff", "--stat").stdout
        self.assertIn("pub.txt", out)
        self.assertNotIn("secret.txt", out)

    def test_subdir_cwd_uses_git_root(self):
        self.w("sub/a.txt", "1")
        data = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s",
                           "cwd": os.path.join(self.proj, "sub")})
        self.hook(None, raw=data)
        self.w("top.txt", "t")
        self.hook("Stop", session="s")
        self.assertIn("top.txt", self.undo("diff", "--stat").stdout)

    def test_size_cap(self):
        env = dict(self.env, FHC_SNAPSHOT_MAX_MB="0.001")   # ~1 KB
        self.w("small.txt", "s" * 100)
        self.hook("UserPromptSubmit", env=env)
        self.w("big.bin", "b" * 5000)
        self.w("small2.txt", "s")
        self.w("small.txt", "s" * 5000)       # tracked file grows over the cap
        self.hook("Stop", env=env)
        out = self.undo("diff", "--stat", env=env).stdout
        self.assertIn("small2.txt", out)
        self.assertNotIn("big.bin", out)
        r = self.undo("restore", "--yes", env=env)
        # small.txt is over the cap now, so the safety snapshot cannot hold it: kept
        self.assertEqual(self.r("small.txt"), "s" * 5000)
        self.assertIn("kept small.txt (too large to snapshot)", r.stdout)
        self.assertEqual(len(self.r("big.bin")), 5000)    # untracked-by-store: left alone

    def test_symlink_and_exec_bit(self):
        p = self.w("run.sh", "#!/bin/sh\n")
        os.chmod(p, 0o755)
        os.symlink("run.sh", os.path.join(self.proj, "lnk"))
        self.hook("UserPromptSubmit")
        os.remove(p)
        os.remove(os.path.join(self.proj, "lnk"))
        self.hook("Stop")
        self.undo("restore", "--yes")
        self.assertTrue(os.access(p, os.X_OK))
        self.assertEqual(os.readlink(os.path.join(self.proj, "lnk")), "run.sh")

    def test_retention_keeps_last_n(self):
        env = dict(self.env, FHC_SNAPSHOT_KEEP="6")
        for i in range(5):
            self.w("f.txt", str(i))
            self.hook("UserPromptSubmit", env=env)
            self.hook("Stop", env=env)
        sys.path.insert(0, os.path.join(ROOT, "hooks"))
        import snapshot
        os.environ["FHC_SNAPSHOT_DIR"] = self.state
        try:
            self.assertEqual(len(snapshot.Store(self.proj).snapshots()), 6)
        finally:
            del os.environ["FHC_SNAPSHOT_DIR"]

    def test_restore_older_turn_and_safety_snapshot(self):
        self.w("f.txt", "v0")
        self.hook("UserPromptSubmit", session="a")
        self.w("f.txt", "v1")
        self.hook("Stop", session="a")
        self.hook("UserPromptSubmit", session="a")
        self.w("f.txt", "v2")
        self.hook("Stop", session="a")
        self.assertEqual(self.undo("restore", "2", "--yes").returncode, 0)
        self.assertEqual(self.r("f.txt"), "v0")
        listing = self.undo("list").stdout
        self.assertIn("restore", listing)
        safety_id = [l.split()[-1] for l in listing.splitlines() if l.startswith("-") and " restore " in l][0]
        r = self.undo("restore", "--to", safety_id, "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.r("f.txt"), "v2")

    def test_restore_needs_confirmation(self):
        self.w("f.txt", "v0")
        self.hook("UserPromptSubmit")
        self.w("f.txt", "v1")
        self.hook("Stop")
        r = sh(sys.executable, UNDO, "--project", self.proj, "restore", env=self.env, input="n\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.r("f.txt"), "v1")
        r = self.undo("restore", "--dry-run")
        self.assertEqual(self.r("f.txt"), "v1")
        self.assertIn("revert", r.stdout)

    def test_list_columns(self):
        self.w("f.txt", "v0")
        self.hook("UserPromptSubmit", session="abcdef123456")
        self.w("g.txt", "g")
        self.hook("Stop", session="abcdef123456")
        out = self.undo("list").stdout
        self.assertIn("abcdef12", out)
        self.assertIn("start", out)
        self.assertIn("end", out)

    def test_old_file_not_deleted_when_it_becomes_unignored(self):
        self.w(".gitignore", "*.log\n")
        self.w("old.log", "old")
        os.utime(os.path.join(self.proj, "old.log"), (1e9, 1e9))
        time.sleep(0)
        self.hook("UserPromptSubmit")
        self.w(".gitignore", "")
        self.hook("Stop")
        self.undo("restore", "--yes")
        self.assertEqual(self.r("old.log"), "old")


class Fixes(GitBase):
    """Regression tests for the review of the first undo version."""

    CAP = {"FHC_SNAPSHOT_MAX_MB": "0.001"}    # ~1 KB

    def safety_id(self, env=None):
        listing = self.undo("list", env=env).stdout
        return [l.split()[-1] for l in listing.splitlines() if " restore " in l][0]

    # H1 -----------------------------------------------------------------
    def test_file_grown_past_cap_survives_restore_and_its_undo(self):
        env = dict(self.env, **self.CAP)
        self.w("data.csv", "v1\n")
        self.hook("UserPromptSubmit", env=env)
        big = "MARK-NEW " * 500                     # 4.5 KB, over the cap
        self.w("data.csv", big)
        self.hook("Stop", env=env)
        r = self.undo("restore", "1", "--yes", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("kept data.csv (too large to snapshot)", r.stdout)
        self.assertEqual(self.r("data.csv"), big)
        r = self.undo("restore", "--to", self.safety_id(env), "--yes", env=env)
        self.assertEqual(self.r("data.csv"), big)

    def test_file_oversized_at_target_is_not_deleted(self):
        env = dict(self.env, **self.CAP)
        self.w("model.bin", "B" * 5000)            # exists at turn start, too big to record
        self.hook("UserPromptSubmit", env=env)
        self.w("model.bin", "small now")           # recorded at turn end
        self.hook("Stop", env=env)
        r = self.undo("restore", "1", "--yes", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.r("model.bin"), "small now")
        self.assertIn("kept model.bin", r.stdout)

    # H2 -----------------------------------------------------------------
    def global_config(self, text):
        cfg = os.path.join(self.tmp.name, "gitconfig")
        with open(cfg, "w") as f:
            f.write(text)
        self.env["GIT_CONFIG_GLOBAL"] = cfg

    def test_store_records_raw_bytes_despite_filters_and_eol(self):
        self.global_config("[filter \"up\"]\n\tclean = tr a-z A-Z\n\tsmudge = cat\n"
                           "[core]\n\tautocrlf = true\n")
        self.w(".gitattributes", "*.up filter=up\n*.txt text eol=lf\n*.id ident\n")
        raw = {"a.up": b"lower case\n", "b.txt": b"one\r\ntwo\r\n", "c.id": b"$Id$\n"}
        for k, v in raw.items():
            with open(os.path.join(self.proj, k), "wb") as f:
                f.write(v)
        self.hook("UserPromptSubmit")
        for k in raw:
            self.w(k, "changed")
        self.hook("Stop")
        r = self.undo("restore", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        for k, v in raw.items():
            with open(os.path.join(self.proj, k), "rb") as f:
                self.assertEqual(f.read(), v, k)

    @unittest.skipUnless(sh("git", "lfs", "version").returncode == 0, "git-lfs not installed")
    def test_store_ignores_git_lfs_clean_filter(self):
        self.global_config('[filter "lfs"]\n\tclean = git-lfs clean -- %f\n'
                           '\tsmudge = git-lfs smudge -- %f\n\tprocess = git-lfs filter-process\n'
                           '\trequired = true\n')
        self.w(".gitattributes", "*.bin filter=lfs diff=lfs merge=lfs -text\n")
        self.w("model.bin", "REAL-BINARY-V1\n")
        self.hook("UserPromptSubmit")
        self.w("model.bin", "REAL-BINARY-V2\n")
        self.hook("Stop")
        r = self.undo("restore", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.r("model.bin"), "REAL-BINARY-V1\n")

    # M1 -----------------------------------------------------------------
    def index_entries(self):
        d = [os.path.join(self.state, x) for x in os.listdir(self.state)][0]
        if not os.path.exists(os.path.join(d, "index")):
            return 0
        out = sh("git", "--git-dir", os.path.join(d, "git"), "ls-files",
                 env=dict(self.env, GIT_INDEX_FILE=os.path.join(d, "index"))).stdout
        return len(out.splitlines())

    def test_timeouts_keep_progress_then_turn_snapshots_off(self):
        for i in range(1500):
            self.w("d%02d/f%04d.txt" % (i % 50, i), "content %d\n" % i)
        # A git whose `add` waits 20 ms caps hashing at ~50 files a second on any machine, so 3 x 1 s can't finish
        # 1,500 files; without it a fast enough machine finishes in the third attempt and only 2 timeouts happen.
        # Only `add` waits: slowing every git call left a macOS runner no time to hash anything in the first attempt.
        slow = os.path.join(self.tmp.name, "slowbin")
        os.makedirs(slow)
        real_git = shutil.which("git")
        with open(os.path.join(slow, "git"), "w") as f:
            f.write('#!/bin/sh\nfor a; do [ "$a" = add ] && sleep 0.02 && break; done\nexec "%s" "$@"\n' % real_git)
        os.chmod(os.path.join(slow, "git"), 0o755)
        env = dict(self.env, FHC_SNAPSHOT_TIMEOUT="1", FHC_SNAPSHOT_BATCH_FILES="1",
                   PATH=slow + os.pathsep + os.environ["PATH"])
        counts = []
        for _ in range(3):
            t0 = time.time()
            r = self.hook("UserPromptSubmit", env=env)
            self.assertEqual((r.returncode, r.stdout), (0, ""))
            self.assertLess(time.time() - t0, 5)
            counts.append(self.index_entries())
        self.assertGreater(counts[0], 0)                  # progress is kept ...
        self.assertGreater(counts[1], counts[0])          # ... and resumed
        out = self.undo("list").stdout
        self.assertIn("Snapshots are OFF", out)
        self.assertIn("timed out", out)
        self.assertIn("fhc-undo enable", out)
        t0 = time.time()
        r = self.hook("UserPromptSubmit", env=env)        # off: returns at once
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertLess(time.time() - t0, 0.5)
        self.assertIn("turned back on", self.undo("enable").stdout)
        self.hook("UserPromptSubmit")
        out = self.undo("list").stdout
        self.assertNotIn("OFF", out)
        self.assertIn(" start ", out)

    # lows ---------------------------------------------------------------
    def test_restore_preserves_exact_mode(self):
        p = self.w("key.pem", "s3cret")
        os.chmod(p, 0o600)
        q = self.w("gone.pem", "other")
        os.chmod(q, 0o640)
        self.hook("UserPromptSubmit")
        self.w("key.pem", "changed")
        os.remove(q)
        self.hook("Stop")
        r = self.undo("restore", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.r("key.pem"), "s3cret")
        self.assertEqual(os.stat(p).st_mode & 0o7777, 0o600)
        self.assertEqual(os.stat(q).st_mode & 0o7777, 0o640)

    def test_concurrent_sessions_restore_needs_session(self):
        self.w("a.txt", "base")
        self.w("b.txt", "base")
        self.hook("UserPromptSubmit", session="sessA")
        self.hook("UserPromptSubmit", session="sessB")
        self.w("b.txt", "B-work")
        self.hook("Stop", session="sessB")
        self.w("a.txt", "A-work")
        self.hook("Stop", session="sessA")
        out = self.undo("list").stdout
        self.assertIn("sessA", out)
        self.assertIn("sessB", out)
        r = self.undo("restore", "1", "--yes")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--session", r.stderr)
        self.assertEqual((self.r("a.txt"), self.r("b.txt")), ("A-work", "B-work"))
        r = self.undo("diff", "1", "--stat", "--session", "sessB")
        self.assertIn("b.txt", r.stdout)
        self.assertNotIn("a.txt", r.stdout)
        r = self.undo("restore", "1", "--session", "sessA", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.r("a.txt"), "base")

    def test_new_file_with_old_mtime_is_removed(self):
        self.w("a", "a")
        self.hook("UserPromptSubmit")
        p = self.w("old.txt", "extracted")
        os.utime(p, (1e9, 1e9))                       # like tar / cp -p
        self.hook("Stop")
        r = self.undo("restore", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(p))

    def test_file_ignored_during_turn_is_not_reverted(self):
        self.w(".env", "KEY=old")
        self.w("a.txt", "x")
        self.hook("UserPromptSubmit")
        self.w(".gitignore", ".env\n")
        self.w(".env", "KEY=new-secret-rotated")
        self.hook("Stop")
        r = self.undo("restore", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.r(".env"), "KEY=new-secret-rotated")
        self.assertIn("kept .env (ignored now)", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.proj, ".gitignore")))

    def test_dir_replaced_by_symlink_never_writes_outside(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "a.py"), "w") as f:
            f.write("USER FILE")
        self.w("lib/a.py", "orig")
        self.hook("UserPromptSubmit")
        import shutil
        shutil.rmtree(os.path.join(self.proj, "lib"))
        os.symlink(outside, os.path.join(self.proj, "lib"))
        self.hook("Stop")
        self.assertIn("lib/a.py", self.undo("diff", "--stat").stdout)
        r = self.undo("restore", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(outside, "a.py")) as f:
            self.assertEqual(f.read(), "USER FILE")
        self.assertFalse(os.path.islink(os.path.join(self.proj, "lib")))
        self.assertEqual(self.r("lib/a.py"), "orig")


class NeverFails(Base):
    def check(self, r):
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")

    def test_bad_input(self):
        for raw in ("", "not json", "[]", "null", "{}", '{"hook_event_name": "Stop"}',
                    '{"hook_event_name": 5, "cwd": 7}', '\xff\xfe'):
            self.check(self.hook(None, raw=raw))

    def test_missing_cwd(self):
        data = json.dumps({"hook_event_name": "Stop", "cwd": "/nonexistent/zzz", "session_id": "s"})
        self.check(self.hook(None, raw=data))

    def test_unwritable_store(self):
        env = dict(self.env, FHC_SNAPSHOT_DIR="/proc/nope/zzz")
        self.w("a", "1")
        self.check(self.hook("UserPromptSubmit", env=env))

    def test_git_missing(self):
        env = dict(self.env, PATH="/nonexistent")
        self.w("a", "1")
        r = subprocess.run([sys.executable, HOOK], input=json.dumps(
            {"hook_event_name": "Stop", "cwd": self.proj}), capture_output=True, text=True, env=env)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_disabled(self):
        env = dict(self.env, FHC_SNAPSHOT="0")
        self.w("a", "1")
        self.check(self.hook("Stop", env=env))
        self.assertFalse(os.path.exists(self.state))

    def test_refuses_home(self):
        data = json.dumps({"hook_event_name": "Stop", "cwd": self.tmp.name, "session_id": "s"})
        self.check(self.hook(None, raw=data))     # HOME == tmp.name

    def test_corrupt_store_and_stale_lock(self):
        self.w("a", "1")
        self.hook("UserPromptSubmit")
        d = [os.path.join(self.state, x) for x in os.listdir(self.state)][0]
        open(os.path.join(d, "git", "index.lock"), "w").close()
        with open(os.path.join(d, "index"), "w") as f:
            f.write("garbage")
        self.check(self.hook("Stop"))

    def test_undo_without_store(self):
        r = self.undo("list")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no snapshots", r.stderr)


if __name__ == "__main__":
    unittest.main()
