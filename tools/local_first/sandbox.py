"""bubblewrap sandbox for the model's commands and for the check, which runs model-written code.

Visible inside: the system (/usr, /etc) read-only, the configured ro_binds read-only, the worktree read-write with its
.git file read-only, /scratch, a private /tmp. No network, a cleared environment, own user/pid/ipc/uts namespaces.
Nothing else: not $HOME, and not the main repository's git data (it may hold the real fix)."""
import os
import signal
import subprocess
import tempfile

HEAD_CHARS, TAIL_CHARS = 4000, 12000
SYSTEM_DIRS = ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib32", "/lib64")


def cap_output(text):
    if len(text) <= HEAD_CHARS + TAIL_CHARS:
        return text
    return (f"{text[:HEAD_CHARS]}\n[... output truncated: showing the first {HEAD_CHARS} and last {TAIL_CHARS} "
            f"characters; redirect to a file under /scratch to see more ...]\n{text[-TAIL_CHARS:]}")


def run_captured(argv, timeout):
    """(exit code, or None on timeout; combined output, its middle dropped when long). Kills the process group."""
    keep = (HEAD_CHARS + TAIL_CHARS) * 4
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                             start_new_session=True)
        try:
            try:
                rc = p.wait(timeout=max(timeout, 0.1))
            except subprocess.TimeoutExpired:
                rc = None
        finally:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()
        size = out.seek(0, os.SEEK_END)
        out.seek(0)
        if size <= 2 * keep:
            data = out.read()
        else:
            data = out.read(keep)
            out.seek(size - keep)
            data += b"\n[...]\n" + out.read()
    return rc, data.decode("utf-8", "replace")


def _within(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


class BwrapSandbox:
    def refuse_binds(self, worktree, common_dir, repo, home):
        """A message when a mount would show the main repository's git data or the home folder, else None."""
        common, home = os.path.realpath(common_dir), os.path.realpath(home)
        if _within(home, worktree):
            return "the worktree is, or contains, the home folder"
        if _within(common, worktree) or any(_within(common, os.path.realpath(d)) for d in SYSTEM_DIRS):
            return "the main repository's git data is inside a folder the sandbox shows"
        for p in repo.get("ro_binds", []):
            real = os.path.realpath(p)
            if _within(common, real) or _within(real, common):
                return f"ro_binds entry {p} would show the main repository's git data"
            if _within(home, real):
                return f"ro_binds entry {p} would show the whole home folder"
            if not os.path.exists(real):
                return f"ro_binds entry {p} does not exist"
        return None

    def argv(self, worktree, cmd, scratch, repo):
        a = ["bwrap", "--die-with-parent", "--new-session", "--unshare-user", "--unshare-pid", "--unshare-ipc",
             "--unshare-uts", "--unshare-net", "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc"]
        for d in ("/bin", "/sbin", "/lib", "/lib32", "/lib64"):
            if os.path.islink(d):
                a += ["--symlink", os.readlink(d), d]
            elif os.path.isdir(d):
                a += ["--ro-bind", d, d]
        a += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        for p in repo.get("ro_binds", []):
            a += ["--ro-bind", os.path.realpath(p), p]
        a += ["--bind", worktree, worktree]
        dot_git = os.path.join(worktree, ".git")
        a += ["--ro-bind", dot_git, dot_git]
        if scratch:
            a += ["--bind", scratch, "/scratch"]
        env = {"PATH": ":".join(repo.get("path_dirs", []) + ["/usr/local/bin", "/usr/bin", "/bin"]),
               "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8", "TERM": "dumb", "PYTHONDONTWRITEBYTECODE": "1"}
        env.update(repo.get("env", {}))
        a += ["--remount-ro", "/", "--clearenv"]
        for k, v in env.items():
            a += ["--setenv", k, v]
        script = (repo.get("init") or "") + '\nexec /bin/bash -c "$1"'
        return a + ["--chdir", worktree, "/bin/bash", "-c", script, "bash", cmd]

    def probe(self, worktree, repo):
        """None when the sandbox starts with these mounts, else why not."""
        try:
            rc, text = run_captured(self.argv(worktree, "true", None, repo), 60)
        except OSError as e:
            return f"bwrap cannot be run: {e}"
        return None if rc == 0 else f"bwrap does not work here (exit {rc}): {text.strip()[-500:]}"

    def run(self, worktree, cmd, timeout, scratch, repo):
        return run_captured(self.argv(worktree, cmd, scratch, repo), timeout)
