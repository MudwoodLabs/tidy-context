# Design: fhc-undo restore v2 ("undo this turn")

Status: draft for review, 2026-12-09. No code yet.

## Why

Two review rounds of `fhc-undo restore` (v1) found data loss, then new data loss of the same kind after the
fixes (docs/undo-and-history.md, "Status"). v1 tries to make the whole project equal a past snapshot. That has to
reason about every path in the project, including paths the store never recorded (oversized, ignored, unreadable,
inside nested repos, under symlinked directories, recorded with filters). Each of those has been a defect.

v2 does something narrower: it reverses the changes one turn made, and only where each file is still exactly as
that turn left it.

## Definitions

- `S`, `E`: the start and end snapshots of turn N of session X.
- `C`: the project on disk now.
- A path's **state** is one of: absent; regular file (raw bytes, exact mode bits); symlink (target string);
  **unknown** (exists but not recorded: oversized, ignored, unreadable, nested repo, under a symlinked directory,
  special file, or recorded before the raw-bytes store change).
- `D` = the paths whose state differs between `S` and `E`, compared as recorded.

## Rule

For every path `p` in `D`:

1. If `p`'s state in `S` or in `E` is unknown, `p` is **refused** ("not recorded at the start/end of the turn").
2. Read `p`'s state in `C` now (raw bytes, no filters, mode, type). If it cannot be read, `p` is refused.
3. If `p`'s state in `C` is not exactly its state in `E`, `p` is refused ("changed since turn N ended").
4. Otherwise `p` is planned: set it to its state in `S`.

No path outside `D` is read for writing, changed or deleted. Planning ends before any change is made.

**All or nothing by default.** If any path is refused, nothing is changed and the refusals are listed.
`--partial` applies only the planned paths and lists the refused ones.

Undoing several turns (`restore N` for N older than the last turn) applies the turns newest first, each turn
planned against the project as the previous step will leave it; the whole chain is planned before any change.

## Why this closes the known cases

| Case (review) | v2 outcome |
|---|---|
| File grew past the size cap (H1) | its state in `E` is unknown: refused |
| git-lfs / clean filter (H2), and old filtered snapshots (M-A) | an old filtered blob never equals raw bytes on disk: refused; files the turn did not touch are not in `D` |
| Unreadable file (M-B) | refused at step 2 |
| Nested repo / symlinked directory at the target (M-C) | its files' state in `S` is unknown: refused; unchanged files are not in `D` |
| Edits made after the turn, by you or another session | step 3 refuses them |
| File created in the turn with an old mtime | in `D` (absent in `S`), removed only if unchanged since `E` |

## Applying

- Each write goes to a temp file in the same directory, is fsynced and renamed over the path. The parent path is
  checked to contain no symlink before the write; directories are created as needed.
- Removals delete only the file. A directory is removed only if it is empty and was absent in `S`.
- Before the first change, fhc-undo writes a **redo record** (turn, paths, their `E` states as store objects).
  `fhc-undo redo` applies it back with the same rule, with `S` and `E` swapped. Because every changed path held
  exactly its `E` content, which the store already has, no safety snapshot is needed and nothing is lost.
- If a write fails midway, fhc-undo stops, prints what was applied, and `redo` restores those paths.

## Dropped from v1

- `restore --to ID` (make the project equal any snapshot). The redo record replaces its one safe use.
- The mtime heuristic and the fhc-meta ignored/skipped lists for deciding deletions: v2 never deletes a path
  that is not in `D`.

## Unchanged

The snapshot hook, the store layout and `list`/`diff`. The hook keeps recording what v1 records; v2 needs only
that unknown paths are marked as unknown, which fhc-meta already does for oversized and ignored paths and must
add for unreadable, nested-repo and symlinked-directory paths.

## Acceptance tests

Every probe from both reviews becomes a test that must end with no file lost: p1/p1b (cap), p2 (ignored during
turn), p3 (directory replaced by symlink), p4 (modes), p6 (lfs, fresh and upgraded store), p7 (two sessions),
p9 (old mtime), r1 (unreadable), n1 N1/N2 (nested repo, symlinked directory), plus: an edit after the turn
(refused), `--partial`, a multi-turn chain, a failed write midway followed by `redo`.

## Review plan

Per the review conventions for a design: two hostile Opus reviewers with different lenses (1: filesystem
semantics and data loss; 2: sequences: multi-turn chains, redo, concurrent sessions, failure midway), then check
that the revised plan does what its review table says. The review conventions also list a sandboxed security pass for designs; fhc
is not a trust boundary, so that is the maintainer's call.
