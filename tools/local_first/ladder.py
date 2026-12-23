"""The run: tiers in order, each up to its tries, until the check passes. Everything happens in private copies; the
user's worktree is written once, at the end, with a change set that passed the check."""
import contextlib
import fcntl
import json
import os
import signal
import tempfile
import time

from . import changes
from .agent import ServerLost, run_agent
from .filetools import Tools
from .server import Server
from .worktree import Refuse, Worktree, git

FEEDBACK_CHARS = 3000
EXIT = {"fixed": 0, "not_fixed": 1, "unavailable": 1, "server_lost": 1, "worktree_changed": 1, "in_the_way": 1,
        "refused": 2, "busy": 3, "off": 3, "error": 4, "interrupted": 4}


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

    def check(self):
        """Inside deferred(): raise the signal that is waiting, here, where the caller can undo what it did."""
        if self.pending and not self.done:
            self.done = True
            raise Interrupted(self.pending)

    def shield(self):
        self.done = True

    def ignore(self):
        """For the end of the process: Python's shutdown gives handled signals back their default, which kills, and
        leaves ignored ones ignored."""
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)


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
            other = os.fsdecode(git(repo["path"], "rev-parse", "--git-common-dir")).strip()
        except Refuse:
            continue
        if os.path.realpath(os.path.join(repo["path"], other)) == common_dir:
            return repo
    return {}


def write(path, text):
    with open(path, "w", encoding="utf-8", errors="backslashreplace") as f:
        f.write(text)


def prompt_for(task, check, protect, feedback):
    text = (f"{task.rstrip()}\n\n---\nYou are working in a repository: your tools start at its root. git does not "
            "work and there is no network. The work is accepted when at least one file is changed and this command, "
            f"run in the same sandbox, exits 0:\n    {check}\n")
    if protect:
        text += f"Do not edit these, changes to them are dropped before the check: {', '.join(protect)}\n"
    text += "New files that the repository's .gitignore ignores, and changes to .gitignore files, do not count.\n"
    if feedback:
        text += ("\nAn earlier attempt at this task failed. Its changes were undone: you start again from the "
                 f"original files. {feedback}\n")
    return text


class Run:
    def __init__(self, cfg, sandbox, signals, home, lock_path, result, out):
        self.cfg, self.sandbox, self.signals, self.home = cfg, sandbox, signals, home
        self.lock_path, self.result, self.out = lock_path, result, out

    @contextlib.contextmanager
    def folder(self):
        """A private folder that is gone afterwards, whatever a command left in it."""
        path = tempfile.mkdtemp(dir=self.work)
        try:
            yield path
        finally:
            with self.signals.deferred():
                changes.remove_tree(path)

    def run(self, task, check, directory, protect):
        self.wt = wt = Worktree(directory)
        wt.preflight()
        if not task.strip():
            raise Refuse("the task on stdin is empty")
        self.repo = repo_settings(self.cfg, wt.common_dir)
        why = self.sandbox.refuse_binds(wt.root, wt.common_dir, self.repo, self.home)
        if why:
            raise Refuse(why)
        base = os.path.join(self.home, ".cache", "fhc", "local-work")
        os.makedirs(base, exist_ok=True)
        self.work = base
        with self.folder() as self.work:
            self.originals = changes.Originals(wt.root, wt.tracked, os.path.join(self.work, "originals"))
            self.protect = changes.protected_paths(wt.root, protect, self.originals.manifest)
            with self.folder() as empty:
                why = self.sandbox.probe(empty, wt.root, self.repo)
            if why:
                raise Refuse(why)
            rc, self.baseline = self.check(check, max(t["wall"] for t in self.cfg["tiers"]), {})
            write(os.path.join(self.out, "baseline.log"), self.baseline)
            self.result["baseline_exit"] = rc
            if rc == 0:
                raise Refuse("the check already passes on the untouched files, so it proves nothing")
            held = lock(self.lock_path)
            try:
                found = self.tiers(task, check)
                if found:
                    self.deliver(found)
            finally:
                held.close()

    def check(self, cmd, timeout, change_set):
        """Run the check in a fresh copy of the originals plus the change set: what is checked is what would be
        delivered. In the sandbox, because it runs code the model wrote."""
        with self.folder() as d:
            copy, scratch = os.path.join(d, "tree"), os.path.join(d, "scratch")
            os.mkdir(scratch)
            changes.apply(self.originals.fresh(copy), change_set, self.originals)
            rc, text = self.sandbox.run(copy, self.wt.root, cmd, timeout, scratch, self.repo)
        return rc, text + (f"\n(check stopped after {timeout} s)" if rc is None else "")

    def tiers(self, task, check):
        """The change set that passed, or None. Every server this run started is stopped when it returns or raises."""
        feedback, passed = None, None
        for tier in self.cfg["tiers"]:
            server = Server(tier, os.path.join(self.out, f"server-{tier['name']}.log"),
                            self.signals)
            try:
                try:
                    why = server.ready()
                    if why:
                        self.result["skipped"].append({"tier": tier["name"], "reason": why})
                        continue
                    for attempt in range(1, tier["tries"] + 1):
                        passed, feedback = self.one_try(tier, attempt, task, check, feedback)
                        if passed:
                            break
                finally:
                    with self.signals.deferred():
                        self.stop(server)
            except Interrupted:        # it may have come before deferred() took hold; a second one is ignored
                self.stop(server)
                raise
            if passed:
                return passed
        self.result["outcome"] = "not_fixed" if self.result["tries"] else "unavailable"
        if not self.result["tries"]:
            self.result["reason"] = "every tier was unavailable: " + "; ".join(
                f"{s['tier']}: {(s['reason'].splitlines() or [''])[0]}" for s in self.result["skipped"])
        return None

    def stop(self, server):
        """Stop `server` if it still has to be, and note what went wrong, once."""
        problem = server.stop()
        if problem and problem not in self.result["stop_problems"]:
            self.result["stop_problems"].append(problem)

    def deliver(self, change_set):
        """Write the change set into the user's worktree: all of it or nothing, and only when nobody touched it."""
        why = self.wt.moved()
        if why:
            raise changes.WorktreeChanged(why)
        runs = self.wt.run_by_git(change_set)
        self.result["git_runs"] = runs[:200]     # before the write: a partly written worktree needs the warning too
        with self.signals.deferred():
            try:
                changes.deliver(self.wt.root, change_set, self.originals, self.signals.check)
            except changes.RollbackFailed:
                raise
            except BaseException:            # nothing of the change is left in the worktree
                self.result["git_runs"] = []
                raise
            finally:                         # written, put back or not: a signal that comes now must not replace that
                self.signals.shield()
            self.result.update(outcome="fixed", worktree="fixed")

    def one_try(self, tier, attempt, task, check, feedback):
        """(change set or None, feedback for the next try)."""
        folder = os.path.join(self.out, f"try-{attempt}-{tier['name']}")
        os.makedirs(folder, exist_ok=True)
        start = time.time()
        row = {"tier": tier["name"], "try": attempt, "check_exit": None, "tool_calls": 0, "prompt_tokens": 0,
               "caps_hit": [], "seconds": 0, "reason": None}
        self.result["tries"].append(row)
        self.result.update({"tier": tier["name"], "try": attempt, "diff": None})
        try:
            with self.folder() as d:
                copy, scratch = os.path.join(d, "tree"), os.path.join(d, "scratch")
                os.mkdir(scratch)
                self.originals.fresh(copy)
                self.agent(tier, prompt_for(task, check, self.protect, feedback), copy, scratch, start, row, folder)
                try:
                    found = changes.collect(copy, self.originals, self.protect, self.wt.ignored)
                    if found.changes:
                        with open(os.path.join(folder, "diff.patch"), "wb") as f:
                            f.write(changes.patch(found.changes, self.originals, os.path.join(d, "patch")))
                        self.result["diff"] = f.name
                except (changes.TooMuch, Refuse) as e:
                    row["reason"] = f"the changes cannot be used: {e}"
                    return None, f"Its changes could not be used: {e}."
            self.note(found)
            if found.changes:
                rc, text = self.check(check, tier["wall"], found.changes)
                row["check_exit"] = rc
            else:
                rc, text = 1, self.baseline          # nothing to check: it would fail as it did before
            write(os.path.join(folder, "check.log"), text)
            self.result["last_check_log"] = os.path.join(folder, "check.log")
            row["reason"] = ("no files were changed" if not found.changes else "check passed" if rc == 0 else
                             "check timed out" if rc is None else f"check failed (exit {rc})")
            if rc == 0:
                return found.changes, None
        finally:
            row["seconds"] = round(time.time() - start, 1)
        said = "" if found.changes else "It changed no files that count. "
        if found.protected:
            said += f"It edited protected files ({', '.join(found.protected[:10])}), which was dropped. "
        if found.dropped:
            said += "Also dropped: " + ", ".join(f"{p} ({why})" for p, why in found.dropped[:10]) + ". "
        if found.ignored:
            said += (f"{len(found.ignored)} new files were dropped because the repository ignores them: "
                     f"{', '.join(found.ignored[:10])}. ")
        return None, said + f"The check's output ended with:\n```\n{text[-FEEDBACK_CHARS:]}\n```"

    def agent(self, tier, prompt, copy, scratch, start, row, folder):
        record, deadline = {}, start + tier["wall"]
        tools = Tools(copy, lambda cmd, t: self.sandbox.run(copy, self.wt.root, cmd, t, scratch, self.repo), deadline,
                      self.wt.root)
        try:
            run_agent(tier, prompt, tools, deadline, record)
        except ServerLost as e:
            row["reason"] = f"server lost: {e}"
            raise
        finally:
            row.update(tool_calls=record.get("tool_calls", 0), prompt_tokens=record.get("prompt_tokens", 0),
                       caps_hit=record.get("caps", []))
            try:
                write(os.path.join(folder, "transcript.json"), json.dumps(record, indent=1))
            except RecursionError:
                write(os.path.join(folder, "transcript.json"), "{}")

    def note(self, found):
        """Add what was left out of a try's changes to the result."""
        r = self.result
        r["protected_touched"] = sorted(set(r["protected_touched"]) | set(found.protected))[:200]
        r["dropped"] = [list(x) for x in sorted({tuple(x) for x in r["dropped"]} | set(found.dropped))][:200]
        r["ignored_dropped"] += len(found.ignored)
        r["ignored_files"] = sorted(set(r["ignored_files"]) | set(found.ignored))[:200]
