# Undo snapshots and history search

fhc lets the model edit files only through Bash, so Claude Code's `/rewind` cannot restore
its edits. Two standalone tools fill the gap. Both are Python 3 stdlib only.

| File | Purpose |
| --- | --- |
| `hooks/snapshot.py` | Hook: records the working tree at the start and end of each turn |
| `tools/fhc-undo` | `list`, `diff`, `restore` over those snapshots |
| `tools/fhc-history` | Search / list Claude Code session transcripts for the project |

## Status (2026-12-09): restore is experimental, snapshots are opt-in

fhc registers the snapshot hook only with `FHC_SNAPSHOT=1`. Two review rounds found cases where `fhc-undo restore`
loses or mangles files; the second round found new ones of the same kind, so restore is being redesigned
rather than patched again. Known open cases at commit 437a6eb:

- A file the user cannot read is overwritten with older content that the safety snapshot does not hold.
- Files inside a nested git repo, or under a symlinked directory, at the target are deleted if the turn removed
  the nested `.git` or replaced the symlink.
- After upgrading, restoring a turn recorded before the git-lfs/clean-filter fix reverts every filtered file
  (LFS pointers written over real files), including ones the turn never touched, and the preview does not show it.

All three can be undone with the printed safety snapshot id, except the unreadable file's newest content.
`fhc-undo list` and `fhc-undo diff` only read the store and are safe. `fhc-history` is unaffected.

## Integration (what fhc needs to do)

Register `hooks/snapshot.py` for two events in the `--settings` JSON that fhc already
writes to a temp file. Verified against Claude Code 2.1.340 with `claude -p`.

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "python3 /ABS/PATH/hooks/snapshot.py", "timeout": 60}]}
    ],
    "Stop": [
      {"hooks": [{"type": "command", "command": "python3 /ABS/PATH/hooks/snapshot.py", "timeout": 60}]}
    ]
  }
}
```

The hook reads the event JSON from stdin and uses `hook_event_name` (`UserPromptSubmit`
-> kind `start`, `Stop` -> kind `end`), `session_id` and `cwd`. All three were confirmed
present in a live run. It writes nothing to stdout (UserPromptSubmit stdout would be
injected into the model's context), always exits 0, and logs errors to
`<store>/fhc-snapshot.log`. Manual use: `snapshot.py start|end` with `{"cwd": ...}` on stdin.
If fhc already registers other hooks for these events, add this as one more entry in the
same `hooks` array.

Install the tools: put `tools/fhc-undo` and `tools/fhc-history` on PATH (or symlink them).
`fhc-undo` loads `hooks/snapshot.py` from `../hooks/` relative to its real path (symlinks
are followed); set `FHC_HOOKS_DIR` if you install them elsewhere.

### Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `FHC_SNAPSHOT` | off | fhc registers the hook only with `1` (also `true`/`yes`/`on`); run by hand, `0` disables it |
| `FHC_SNAPSHOT_MAX_MB` | `5` | files larger than this are not recorded |
| `FHC_SNAPSHOT_KEEP` | `100` | snapshots kept (two per turn, so 50 turns) |
| `FHC_SNAPSHOT_MAX_STORE_MB` | `2048` | oldest snapshots are dropped past this size |
| `FHC_SNAPSHOT_MAX_FILES` | `100000` | new+modified file count above which the hook gives up |
| `FHC_SNAPSHOT_TIMEOUT` | `50` | seconds before the hook aborts itself |
| `FHC_SNAPSHOT_MAX_TIMEOUTS` | `3` | consecutive timed-out attempts after which snapshots are turned off for that project |
| `FHC_SNAPSHOT_BATCH_FILES` | `2000` | files hashed per `git add` call; progress is saved after each batch |
| `FHC_SNAPSHOT_DIR` | `$XDG_STATE_HOME/fhc/snapshots` (`~/.local/state/...`) | store base |
| `FHC_PROJECT_DIR` | git toplevel of `cwd`, else `cwd` | project root override |
| `FHC_HOOKS_DIR` | `../hooks` | where `fhc-undo` finds `snapshot.py` |
| `XDG_CACHE_HOME`, `CLAUDE_CONFIG_DIR` | `~/.cache`, `~/.claude` | used by `fhc-history` |

The same `FHC_SNAPSHOT_*` values must be in the environment of `fhc-undo` for the size cap
to agree (defaults agree).

## How snapshots work

* Store: `<base>/<sha1(project root)[:16]>/git` is a private repository used with
  `GIT_DIR`, `GIT_WORK_TREE` and its own index file. The project's `.git`, index, stash,
  branches, hooks and config are never read for writing or modified (a test compares
  `git status`, `stash list`, refs, history and the index before and after).
* Each snapshot is a parentless commit at `refs/snap/<time_ns>`; subject
  `fhc <kind> <session> <iso time>`. Blobs are shared, so unchanged files cost nothing.
  The message also carries an `fhc-meta: {json}` line: the paths that exist but were not
  recorded (`skipped`: over the size cap or special files; `ignored`: ignored files and
  directories, up to 20000 entries), recorded files the ignore rules now match
  (`ignored_tracked`) and the exact permission bits of recorded files.
* Raw bytes: the store's `info/attributes` is `* -filter -text -eol -ident
  -working-tree-encoding`, which overrides the project's `.gitattributes` and the user's
  config, so git-lfs or any other clean filter, `autocrlf`/`eol` and `ident` never change
  what is stored (tested with git-lfs, a `tr a-z A-Z` clean filter and CRLF files under
  `core.autocrlf=true`).
* Timeouts: files are hashed in batches and the store's index is written after each, so
  a snapshot that runs out of time (`FHC_SNAPSHOT_TIMEOUT`) keeps what it hashed and the
  next attempt resumes. After `FHC_SNAPSHOT_MAX_TIMEOUTS` timed-out attempts in a row the
  hook stops trying for that project (it returns at once, still silent, exit 0) and
  writes the reason to `<store>/disabled`; `fhc-undo list` then says snapshots are off
  and why. `fhc-undo enable` turns them back on (the next attempt resumes from the saved
  progress). A successful snapshot resets the count.
* What is recorded: files git would consider (untracked + modified), honouring the
  project's `.gitignore`, `.git/info/exclude` and the user's global excludes, minus files
  over the size cap, plus built-in skips (`node_modules/`, `.venv/`, `venv/`,
  `__pycache__/`, `.mypy_cache/`, `.pytest_cache/`, `.ruff_cache/`, `.tox/`, `.gradle/`,
  `.next/`, `*.pyc`, `.DS_Store`). In a non-git directory the same defaults apply
  (`.gitignore` files inside it are still honoured by git). Nested repositories and
  `.git` are skipped. Refuses to snapshot `$HOME` or `/`.
* Retention: oldest refs beyond `FHC_SNAPSHOT_KEEP` are deleted and the store is
  `git gc --prune=now`-ed (on drops, and every 20th snapshot at turn end).

## fhc-undo

```
fhc-undo list [-n 20]            sessions; then time, session, kind, files changed since previous snapshot
fhc-undo diff [N] [--session S] [--stat]       turn N (1 = last) of a session: start vs end of turn
fhc-undo restore [N] [--session S] [--yes] [--dry-run]
fhc-undo restore --to ID         ID from `list` (e.g. the safety snapshot of an earlier restore)
fhc-undo enable                  turn snapshots back on after repeated timeouts
```

Turns are numbered per session (1 = that session's last turn). `list` first prints the
sessions, most recent first; `diff N` and `restore N` use the most recent session unless
`--session ID` (an id or unique prefix) names another. If another session recorded turns
after the chosen turn started (two sessions in one project at once), `restore N` refuses
without an explicit `--session`, because restoring the whole tree would also revert that
session's edits; with `--session` it proceeds and says so.

`--project DIR` selects the project; otherwise the git root of the current directory, or
the nearest parent directory that has a store (non-git projects used from a subfolder).

`restore N` returns the files the store tracks to their state at the start of turn N:
modified/deleted files are rewritten (symlinks and exact permission bits preserved),
files created since then are removed (empty parent directories pruned). It prints the
plan, asks `Proceed? [y/N]` unless `--yes` (non-interactive runs without `--yes` abort),
then records a safety snapshot (kind `restore`) first; its id is printed so
`fhc-undo restore --to ID` undoes the restore.

The rule: restore changes or deletes a path only if its current content is in that
safety snapshot, so every change can be undone. Everything else is kept and listed as
`kept PATH (why)`:

* a file over the size cap now, or skipped by the safety snapshot (`too large to snapshot`);
* a file that exists but is not recorded now, e.g. ignored (it is not overwritten);
* a recorded file that the ignore rules match now, e.g. `.env` after `.env` was added to
  `.gitignore` during the turn (`ignored now`: ignored files are never touched);
* a file that was over the cap or ignored when the target was recorded (it existed then,
  so it is not deleted, e.g. after a `.gitignore` edit during the turn);
* a path under a symlink or file that is not being restored itself.

Whether a file "was created since the target" is decided from the target's recorded and
not-recorded path lists, not from mtime, so a file extracted with an old mtime (`tar`,
`cp -p`) during the turn is removed. (Snapshots taken before this metadata existed, or
with more than 20000 ignored entries, fall back to mtime: a file older than the target
is kept.) A directory replaced by a symlink
during the turn is handled: the symlink is removed (it is in the safety snapshot) and the
directory's files are rewritten inside the project, never through the symlink. Files
under `.git` are never touched.

## fhc-history

```
fhc-history [--project DIR] [--all-projects] [--days N] [--fhc-only] [--limit 30] WORDS...
fhc-history --list [--project DIR] [--all-projects] [--days N] [--fhc-only]
```

Searches `~/.claude/projects/<cwd, non-alphanumerics -> "-">/<id>.jsonl` and
`<id>/subagents/*.jsonl` for the git root of the current directory plus every git
worktree of it (and subfolder sessions, verified by their `cwd`). All WORDS must occur,
case-insensitively, in one block: user text, assistant text, a tool command (Bash
`command` etc.) or a tool result (string or list content). Output is newest first:
time, session id, role/kind (`user`, `assistant`, `tool_use:Bash`, `tool_result`),
`[fhc]` marker, `path:line`, and an excerpt. Duplicate transcript lines (same `uuid`) are
shown once. Exit code 1 when nothing matches. `--list` prints id, start, last, number of
real user prompts, whether fhc ran it (`~/.cache/fhc/sessions/<id>.json` exists, honouring
`XDG_CACHE_HOME`) and the first prompt. Read-only.

## Limitations

* Only changes made while the hooks ran are recoverable; edits between a `Stop` and the
  next `UserPromptSubmit` (by the user) are recorded in the next start snapshot.
* Restoring turn N also reverts everything after it (later turns, other sessions and
  manual edits) for tracked files; use `restore --to` on the safety snapshot to get back.
* The first snapshot of a large tree is slow (it hashes everything; a tree that cannot be
  hashed within the timeout over `FHC_SNAPSHOT_MAX_TIMEOUTS` attempts gets snapshots
  turned off, see above); later ones only stat the tree (measured below). Disk: one copy
  of every recorded file version.
* Ignored/oversized files, `.git`, and anything outside the project root (e.g. `rm -rf ~/x`,
  databases, installed packages) cannot be restored. Ownership, ACLs, xattrs and
  timestamps are not restored; permission bits are.
* Background processes that keep writing during a turn can race the end snapshot.
* Subagents do not fire `UserPromptSubmit`; their edits fall inside the parent turn.
* Measured on a private repo (2865 tracked files, 375 MB incl. ignored): first
  snapshot 2.5-3.5 s, later snapshots about 0.12 s (0.08 s before the metadata line was
  added), store 33 MB.
