"""The run: tiers in order, each up to its tries, until the check passes; otherwise the worktree is put back."""
import contextlib
import fcntl
import hashlib
import json
import os
import signal
import shutil
import tempfile
import time

from .agent import ServerLost, run_agent
from .filetools import Tools
from .server import Server
from .worktree import Protected, Refuse, Worktree, git

FEEDBACK_CHARS = 3000
EXIT = {"fixed": 0, "not_fixed": 1, "unavailable": 1, "server_lost": 1, "interrupted": 1, "error": 1,
        "refused": 2, "busy": 3}


class Interrupted(BaseException):
    """A signal. BaseException, so no `except Exception` on the way swallows it."""


class Busy(Exception):
    pass


class Signals:
    """SIGINT, SIGTERM and SIGHUP raise Interrupted once; inside deferred() they wait until the block is done, and
    after shield() (the final clean-up) they are ignored."""

    def __init__(self):
        self.depth, self.pending, self.done = 0, None, False
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            if s != signal.SIGHUP or signal.getsignal(s) != signal.SIG_IGN:      # leave nohup alone
                signal.signal(s, self._handle)

    def _handle(self, signum, _frame):
        if self.done:
            return
        if self.depth:
            self.pending = signum
            return
        self.done = True
        raise Interrupted(signum)

    @contextlib.contextmanager
    def deferred(self):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1
            if not self.depth and self.pending and not self.done:
                self.done = True
                raise Interrupted(self.pending)

    def shield(self):
        self.done = True


def lock(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    f = open(path, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise Busy(f"another fhc-local run holds {path}")
    return f


def repo_settings(cfg, common_dir):
    for repo in cfg["repos"]:
        try:
            other = git(repo["path"], "rev-parse", "--git-common-dir").strip()
        except (Refuse, OSError):
            continue
        if os.path.realpath(os.path.join(repo["path"], other)) == common_dir:
            return repo
    return {}


def write(path, text):
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(text)


def prompt_for(task, check, protect, feedback):
    text = (f"{task.rstrip()}\n\n---\nYou are working in a repository: your tools start at its root. git does not "
            "work and there is no network. The work is accepted when at least one file is changed and this command, "
            f"run in the same sandbox, exits 0:\n    {check}\n")
    if protect:
        text += f"Do not edit these, changes to them are undone before the check: {', '.join(protect)}\n"
    if feedback:
        text += ("\nAn earlier attempt at this task failed. Its changes were undone: you start again from the "
                 f"original files. {feedback}\n")
    return text


class Run:
    def __init__(self, cfg, sandbox, signals, home, lock_path, result, out):
        self.cfg, self.sandbox, self.signals, self.home = cfg, sandbox, signals, home
        self.lock_path, self.result, self.out = lock_path, result, out

    def check(self, cmd, timeout):
        """The check, in the sandbox: it runs code the model wrote."""
        scratch = tempfile.mkdtemp(prefix="fhc-local-")
        try:
            rc, text = self.sandbox.run(self.wt.root, cmd, timeout, scratch, self.repo)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return rc, text + (f"\n(check stopped after {timeout} s)" if rc is None else "")

    def reset(self, tree=None):
        with self.signals.deferred():
            self.wt.restore(tree)
            self.protected.enforce()

    def run(self, task, check, directory, protect):
        self.wt = wt = Worktree(directory)
        wt.preflight()
        if not task.strip():
            raise Refuse("the task on stdin is empty")
        self.protected = Protected(wt.root, protect)
        self.repo = repo_settings(self.cfg, wt.common_dir)
        why = self.sandbox.refuse_binds(wt.root, wt.common_dir, self.repo, self.home) \
            or self.sandbox.probe(wt.root, self.repo)
        if why:
            raise Refuse(why)
        # One run per worktree, before anything that restores it.
        name = hashlib.sha256(os.fsencode(wt.root)).hexdigest()[:16]
        held = [lock(os.path.join(self.home, ".cache", "fhc", f"local-wt-{name}.lock"))]
        try:
            wt.snapshot()
            try:
                rc, text = self.check(check, max(t["wall"] for t in self.cfg["tiers"]))
            finally:
                self.reset()
            write(os.path.join(self.out, "baseline.log"), text)
            self.result["baseline_exit"] = rc
            if rc == 0:
                raise Refuse("the check already passes on the untouched worktree, so it proves nothing")
            held.append(lock(self.lock_path))
            self.tiers(task, check, protect)
        finally:
            for f in held:
                f.close()

    def tiers(self, task, check, protect):
        feedback, passed, used, done = None, False, 0, False
        try:
            for tier in self.cfg["tiers"]:
                server = Server(tier, os.path.join(self.out, f"server-{tier['name']}.log"))
                try:
                    why = server.ready()
                    if why:
                        self.result["skipped"].append({"tier": tier["name"], "reason": why})
                        continue
                    for attempt in range(1, tier["tries"] + 1):
                        used += 1
                        passed, feedback = self.one_try(tier, attempt, task, check, protect, feedback)
                        if passed:
                            break
                finally:
                    with self.signals.deferred():
                        problem = server.stop()
                        if problem:
                            self.result["stop_problems"].append(problem)
                if passed:
                    break
            if not passed:
                self.result["outcome"] = "not_fixed" if used else "unavailable"
            if not used:
                self.result["reason"] = "every tier was unavailable: " + "; ".join(
                    f"{s['tier']}: {(s['reason'].splitlines() or [''])[0]}" for s in self.result["skipped"])
            done = passed
        finally:
            if not done:             # not passed, or passed and then stopped by a signal or an error
                self.reset()
                self.result["restored"] = True

    def one_try(self, tier, attempt, task, check, protect, feedback):
        self.reset()
        folder = os.path.join(self.out, f"try-{attempt}-{tier['name']}")
        os.makedirs(folder, exist_ok=True)
        start = time.time()
        deadline = start + tier["wall"]
        row = {"tier": tier["name"], "try": attempt, "check_exit": None, "tool_calls": 0, "prompt_tokens": 0,
               "caps_hit": [], "seconds": 0, "reason": None}
        self.result["tries"].append(row)
        self.result.update(tier=tier["name"])
        self.result["try"] = attempt
        record = {}
        scratch = tempfile.mkdtemp(prefix="fhc-local-")
        try:
            tools = Tools(self.wt.root, lambda cmd, t: self.sandbox.run(self.wt.root, cmd, t, scratch, self.repo),
                          deadline)
            try:
                run_agent(tier, prompt_for(task, check, protect, feedback), tools, deadline, record)
            except ServerLost as e:
                row["reason"] = f"server lost: {e}"
                raise
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
            row.update(tool_calls=record.get("tool_calls", 0), prompt_tokens=record.get("prompt_tokens", 0),
                       caps_hit=record.get("caps", []), seconds=round(time.time() - start, 1))
            write(os.path.join(folder, "transcript.json"), json.dumps(record, indent=1))

        with self.signals.deferred():
            touched = self.protected.enforce()           # BEFORE the diff and the check
            tree, nested = self.wt.capture()
            diff = self.wt.diff(tree)
            new_ignored = sorted(self.wt.ignored() - self.wt.orig_ignored)
        write(os.path.join(folder, "diff.patch"), diff)
        self.result["diff"] = os.path.join(folder, "diff.patch")
        for key, found in (("protected_touched", touched), ("nested_git_removed", nested),
                           ("ignored_new", new_ignored[:50])):
            self.result[key] = sorted(set(self.result[key]) | set(found))

        rc, text = self.check(check, tier["wall"])
        self.reset(tree)                                 # drop whatever the check itself wrote
        write(os.path.join(folder, "check.log"), text)
        self.result["last_check_log"] = os.path.join(folder, "check.log")
        empty = tree == self.wt.tree
        passed = rc == 0 and not empty
        row.update(check_exit=rc, seconds=round(time.time() - start, 1))
        row["reason"] = ("check passed" if passed else "no files were changed" if empty else
                         "check timed out" if rc is None else f"check failed (exit {rc})")
        if passed:
            self.result["outcome"] = "fixed"
            return True, None
        feedback = (f"It changed no files. " if empty else "") + \
            (f"It edited protected files ({', '.join(touched)}), which was undone. " if touched else "")
        if rc != 0:
            feedback += (f"The check's output ended with:\n```\n{text[-FEEDBACK_CHARS:]}\n```")
        return False, feedback
