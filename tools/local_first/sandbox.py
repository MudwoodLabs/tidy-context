"""bubblewrap sandbox for the model's commands and for the check, which runs model-written code.

Visible inside: the system (/usr, /etc) read-only, the configured ro_binds read-only, a private copy of the tracked
files read-write at the path of the user's worktree, /scratch, a private /tmp. No network, own user/pid/ipc/uts
namespaces, and no environment but the variables set here: bwrap itself is started without any, because its own is
readable in /proc. Nothing else: not $HOME, not the real worktree, and not the main repository's git data (it may hold
the real fix). Not limited: memory, the number of processes, and the disk space all files take together."""
import json
import os
import select
import shutil
import signal
import subprocess
import tempfile
import time

HEAD_CHARS, TAIL_CHARS = 4000, 12000
KEEP_BYTES = (HEAD_CHARS + TAIL_CHARS) * 4
MAX_FILE_KB = 1 << 20                      # 1 GiB per file
SCRATCH = "/scratch"                        # mounted last, so it hides what else is below it
SYSTEM_DIRS = ("/usr", "/etc", "/bin", "/sbin", "/lib", "/lib32", "/lib64")


def cap_output(text):
    if len(text) <= HEAD_CHARS + TAIL_CHARS:
        return text
    return (f"{text[:HEAD_CHARS]}\n[... output truncated: showing the first {HEAD_CHARS} and last {TAIL_CHARS} "
            f"characters; redirect to a file under /scratch to see more ...]\n{text[-TAIL_CHARS:]}")


def run_captured(argv, timeout, bwrap=False, **popen):
    """(exit code, or None on timeout; combined output). Of long output only the first and last KEEP_BYTES are kept,
    in memory. When this returns or raises, the command is dead: for bwrap, every process of the sandbox is."""
    p = first = read_end = write_end = None
    head, tail, total = bytearray(), bytearray(), 0
    end = time.monotonic() + max(timeout, 0.1)
    try:
        if bwrap:
            read_end, write_end = os.pipe()
            argv = [argv[0], "--info-fd", str(write_end), *argv[1:]]
            popen["pass_fds"] = (write_end,)
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             start_new_session=True, **popen)
        if bwrap:
            os.close(write_end)
            write_end = None
            first = _first_process(read_end, end)
        out, rc = p.stdout.fileno(), None
        while (left := end - time.monotonic()) > 0:
            if select.select([out], [], [], min(left, 0.2))[0]:
                block = os.read(out, 1 << 16)
                if not block:                        # every writer is gone; the command itself may still run
                    try:
                        rc = p.wait(max(end - time.monotonic(), 0))
                    except subprocess.TimeoutExpired:
                        pass
                    break
                total += len(block)
                room = KEEP_BYTES - len(head)
                head += block[:max(room, 0)]
                tail += block[max(room, 0):]
                if len(tail) > 2 * KEEP_BYTES:
                    del tail[:-KEEP_BYTES]
            elif p.poll() is not None:               # it ended, and what it left behind holds the pipe
                rc = p.returncode
                break
    finally:
        _end(p, first)
        for fd in (read_end, write_end, first):
            if fd is not None:
                os.close(fd)
        if p:
            p.stdout.close()
    cut = total > len(head) + len(tail)
    return rc, bytes(head + (b"\n[...]\n" + tail[-KEEP_BYTES:] if cut else tail)).decode("utf-8", "replace")


def _first_process(info, end):
    """A pidfd for the sandbox's first process, whose end is the end of all its processes. None if bwrap failed."""
    data = b""
    while select.select([info], [], [], max(end - time.monotonic(), 0))[0]:
        block = os.read(info, 4096)
        if not block:
            break
        data += block
    try:
        return os.pidfd_open(json.loads(data)["child-pid"])
    except (ValueError, KeyError, OSError):
        return None


def _end(p, first):
    if p is None:
        return
    if first is not None:
        try:
            signal.pidfd_send_signal(first, signal.SIGKILL)
        except ProcessLookupError:
            pass
        select.select([first], [], [], 10)           # readable once the whole pid namespace is gone
    if p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()


def _within(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


class BwrapSandbox:
    def refuse_binds(self, worktree, common_dir, repo, home):
        """A message when a mount would show what must stay hidden, else None."""
        common, home = os.path.realpath(common_dir), os.path.realpath(home)
        if _within(home, worktree):
            return "the worktree is, or contains, the home folder"
        if _within(worktree, SCRATCH):
            return f"the worktree is under {SCRATCH}, where the sandbox puts its own scratch folder"
        if any(_within(common, os.path.realpath(d)) for d in SYSTEM_DIRS):
            return "the main repository's git data is inside a folder the sandbox shows"
        for p in repo.get("ro_binds", []):
            at = os.path.normpath(p)                  # where it is mounted: what a link there points to does not matter
            if _within(at, SCRATCH) or _within(SCRATCH, at):
                return f"ro_binds entry {p} would be hidden by the sandbox's {SCRATCH}"
            for real in {os.path.realpath(p), at}:
                if _within(common, real) or _within(real, common):
                    return f"ro_binds entry {p} would show the main repository's git data"
                if _within(home, real):
                    return f"ro_binds entry {p} would show the whole home folder"
                if _within(worktree, real) or _within(real, worktree):
                    return f"ro_binds entry {p} overlaps the worktree, whose place a private copy takes"
            if not os.path.exists(p):
                return f"ro_binds entry {p} does not exist"
        return None

    def argv(self, copy, worktree, cmd, scratch, repo):
        a = [os.path.realpath(shutil.which("bwrap") or "/usr/bin/bwrap"), "--die-with-parent", "--new-session",
             "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net",
             "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc"]
        for d in ("/bin", "/sbin", "/lib", "/lib32", "/lib64"):
            if os.path.islink(d):
                a += ["--symlink", os.readlink(d), d]
            elif os.path.isdir(d):
                a += ["--ro-bind", d, d]
        a += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        for p in repo.get("ro_binds", []):
            a += ["--ro-bind", os.path.realpath(p), p]
        a += ["--bind", copy, worktree]
        if scratch:
            a += ["--bind", scratch, SCRATCH]
        env = {"PATH": ":".join(repo.get("path_dirs", []) + ["/usr/local/bin", "/usr/bin", "/bin"]),
               "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8", "TERM": "dumb", "PYTHONDONTWRITEBYTECODE": "1"}
        env.update(repo.get("env", {}))
        a += ["--remount-ro", "/", "--clearenv"]
        for k, v in env.items():
            a += ["--setenv", k, v]
        script = f"ulimit -f {MAX_FILE_KB}\n" + (repo.get("init") or "") + '\nexec /bin/bash -c "$1"'
        return a + ["--chdir", worktree, "/bin/bash", "-c", script, "bash", cmd]

    def probe(self, copy, worktree, repo):
        """None when the sandbox starts with these mounts, else why not."""
        try:
            with tempfile.TemporaryDirectory() as scratch:       # with every mount a command gets
                rc, text = self.run(copy, worktree, "true", 60, scratch, repo)
        except OSError as e:
            return f"bwrap cannot be run: {e}"
        return None if rc == 0 else f"bwrap does not work here (exit {rc}): {text.strip()[-500:]}"

    def run(self, copy, worktree, cmd, timeout, scratch, repo):
        return run_captured(self.argv(copy, worktree, cmd, scratch, repo), timeout, bwrap=True, env={}, cwd="/")
