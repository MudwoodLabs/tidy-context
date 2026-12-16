# Proof: fhc-prove and the image-only Read hook

"Tests pass" is the model's word for it. `tools/fhc-prove` turns a claimed fix into evidence a
person can look at: the targeted test failing before and passing after, the full suite, and
side-by-side screenshots and a short video of the app before and after the change.
Python 3 stdlib plus Node with Playwright (only for the visual stage; nothing is installed).

| File | Purpose |
| --- | --- |
| `tools/fhc-prove` | Runs the proof spec on base and change, writes an HTML proof page and `proof.json` |
| `hooks/read_images_only.py` | PreToolUse hook: the Read tool may open images and nothing else (used by `fhc --see`) |
| `tests/test_prove.py`, `tests/prove_fixture.py` | Tests and the toy fixture repository they use |

## fhc-prove

```
fhc-prove [--repo DIR] [--base REF] [--change REF] [--spec FILE] [--out DIR] [--no-visual]
```

* `--base` defaults to `HEAD`. `--change` defaults to the **working tree**: tracked changes plus
  untracked files that are not ignored (earlier proofs under `.fhc/proof/` are left out).
  Give `--change REF` for committed work, e.g. `--base main --change HEAD`.
* `--spec` defaults to `<repo>/.fhc/proof.json`, read from your checkout (it does not have to be
  committed). `--out` defaults to `<repo>/.fhc/proof/<YYYYMMDD-HHMMSS>/`; add `.fhc/proof/` to
  `.gitignore`.
* Exit status: `0` every proof condition holds, `1` the proof failed, `2` usage or spec error
  (nothing was proved), `130` interrupted. Usable later as a `--done` check.

### The spec (written by the model)

```json
{
  "tests": {
    "targeted": "pytest tests/test_cart.py::test_total_includes_last_item",
    "full": "pytest -q",
    "files": ["tests/test_cart.py"],
    "timeout": 600
  },
  "setup": "python3 manage.py seed_demo && exec python3 manage.py runserver 127.0.0.1:8765",
  "url": "http://127.0.0.1:8765/cart",
  "ready_timeout": 60,
  "demo": ".fhc/demo.js",
  "demo_timeout": 90,
  "viewport": [960, 600]
}
```

| key | required | meaning |
| --- | --- | --- |
| `tests.targeted` | yes | shell command for the test that shows the problem |
| `tests.full` | no | full suite, run on change only |
| `tests.files` | no | paths copied from change into base before the base run, so a test the change *added* runs on base and fails for the right reason |
| `tests.timeout` | no (600) | seconds per test command |
| `setup` | with `demo` | starts the app with seeded data, in the foreground (`exec` helps) |
| `url` | with `demo` | polled until it answers (any status below 500) |
| `ready_timeout` | no (60) | seconds to wait for `url` |
| `demo` | no | Playwright script, path relative to the repo root |
| `demo_timeout` | no (90) | seconds for the demo on each side |
| `viewport` | no (`[960, 600]`) | browser and video size |

Commands run with `sh -c` in the worktree root, in their own process group, with
`FHC_PROVE=1`, `FHC_PROVE_SIDE=base|change`, `FHC_PROVE_OUT=<out dir>` and (setup/demo)
`FHC_PROVE_URL`. `GIT_*` variables are removed.

### The demo script

```js
// .fhc/demo.js
module.exports = async ({page, shot, url, side}) => {
  await page.goto(url);
  await shot('cart before save');            // -> <side>/cart-before-save.png
  await page.click('text=Save');
  await page.waitForSelector('.saved');
  await shot('after save', {fullPage: true});
};
```

`page` is a Playwright page (Chromium, headless, default timeout 15 s). `shot(name)` saves a
viewport screenshot (names are slugged, repeats get `-2`, `-3`); the same name on base and
change becomes one side-by-side row. With no `shot` call a `final` screenshot is taken. If
the demo throws or times out, an `at-error` screenshot is attempted and the demo counts as
failed. The whole run is recorded as `<side>/video.webm` (Playwright's VP8 webm at the
viewport size; the fixture's 3 s videos are about 35 KB).

### Stages

1. **Worktrees.** `git worktree add --detach` of base and change into a temp directory. For the
   working tree, a commit object is built with a temporary index (`GIT_INDEX_FILE`), so your
   index, stash, branches and files are not changed. Blobs of untracked files are written to
   the object store unreferenced (as `git stash create` would); `git gc` removes them later.
   Both worktrees are removed and `git worktree prune`d at the end, also on error or on SIGINT, SIGHUP or SIGTERM
   (all three handled the same way, set explicitly so that a SIGINT ignored by a background job's shell still
   stops it; a second signal during the cleanup is ignored). The repository's own git hooks (`post-checkout` etc.)
   do not run: every git call has `-c core.hooksPath=/dev/null`.
2. **Tests.** Targeted on base, targeted on change, full on change. Logs in `logs/`.
3. **Visual** (if `demo`). For base then change: refuse if something already answers at `url`
   (it would be screenshotted instead), start `setup`, wait for `url`, run the demo through a
   small Node harness, then SIGTERM and SIGKILL the setup's process group and wait until `url`
   stops answering. The harness has its own timeout; fhc-prove kills its process group 30 s
   after that.

### Verdict

| condition | passes when |
| --- | --- |
| targeted test fails before the change | base exit is non-zero, not a timeout, and not 4 or 5 (pytest: usage error / nothing collected) |
| targeted test passes after the change | change exit is 0 |
| full test suite passes after the change | change exit is 0 (only if `full` is given) |
| demo ran on base / on change | the app answered, the demo exited 0 and took at least one screenshot (only if `demo` is given) |

Notes (shown, but not failures): screenshots byte-identical on base and change (the demo may not
show the change), a video over 32 MiB, and a base failure whose log suggests the test simply
does not exist on base (`No module named`, `has no attribute`, ...) when `tests.files` is empty.

### Output

```
.fhc/proof/20261209-082724/
  index.html        verdict, conditions, test table, logs (collapsed), base|change screenshots per step, videos
  proof.json        the same as data: verdict, checks, notes, refs and SHAs, every run's exit and time
  logs/             base-targeted.log, change-targeted.log, change-full.log
  base/ change/     <step>.png, video.webm, app.log, demo.log, demo.json (shots, browser console)
```

`index.html` uses only relative links and inline CSS, so the folder can be zipped or copied.
Logs are shown up to their last 60,000 characters with a link to the full file.

**Data:** screenshots and videos must only show seeded or fake data, never real users,
credentials, tokens or customer records. fhc-prove prints this and puts it in the page footer;
it cannot check it.

## read_images_only.py

A PreToolUse hook for the Read tool. A path is allowed only if its extension is png, jpg, jpeg,
gif or webp **and** its first bytes are that format's signature (a `.png` that is text, a JPEG
named `.png`, a PNG named `.txt`, a directory, a missing file or a symlink to a text file are
all denied). Relative paths are resolved against the event's `cwd`.

It can only deny: on allow it prints nothing and exits 0, so Claude Code's normal permission
flow decides; it never returns `allow` and never sets `updatedInput`. A deny is:

```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                        "permissionDecisionReason": "Read is limited to images ..."}}
```

Other tools get no output. Input that is not JSON, or that it does not expect (not an object, a `tool_name` that is
not a string, a relative `file_path` without an absolute string `cwd`, any error while checking) exits 2, a
blocking error: it never fails open.

To use it, run `fhc --see` (or set `FHC_SEE=1`), e.g. `fhc --see -p "look at .fhc/proof/<time>/... .png"`.
fhc then passes `--tools "Bash,Read"` and adds this hook to the settings it passes (after any PreToolUse hooks of
yours), with `"onFailure": "block"` so a hook that cannot start or times out blocks the Read:

```json
{"hooks": {"PreToolUse": [{"matcher": "Read",
  "hooks": [{"type": "command", "command": "python3 \"/ABS/PATH/hooks/read_images_only.py\"",
             "timeout": 10, "onFailure": "block"}]}]}}
```

`--see` refuses to start (exit 2) when hooks would be off (`disableAllHooks` in your `--settings` or any settings
file Claude Code reads, or `allowManagedHooksOnly` in managed settings), and it has no effect for a model in
`FHC_STOCK_MODELS`. Without fhc, the JSON above in `--settings` with `--tools Read` does the same.

Checked once live with Claude Code 2.1.340 (`claude -p --tools Read --settings ...`, in
`bypassPermissions` mode): Read of a `.txt` was blocked with the hook's reason, Read of a `.png`
returned the image. Checked again through `fhc --see -p --model haiku` (Claude Code 2.1.310, default
permission mode, files in the working directory): per the session JSONL, Read of a 1x1 `.png` returned an
`image/png` block, Read of a `.txt` returned the hook's deny reason as an error and the file's text did not appear in
the transcript; with an extra user hook on Read that returned `allow` (it ran: it saved its input), the `.txt` Read
was still denied.

## Limitations

* Linux and macOS (process groups, `sh`). Not tried on macOS.
* A setup that daemonises into another session or process group (e.g. `docker compose up -d`)
  is not killed by fhc-prove; give a foreground command. SIGKILL of fhc-prove itself skips the
  cleanup (worktrees stay in the temp dir until `git worktree prune`; the app keeps running).
* The worktrees contain only what git tracks (plus, for the working tree, unignored untracked
  files): no `node_modules`, virtualenvs, `.env` or local databases. `setup` and the test
  commands must create what they need, or use absolute paths to existing tools.
* Base and change run one after the other on the same `url`; two proofs of the same app at once
  collide on the port.
* "Fails before" is only as good as the targeted test: fhc-prove checks exit codes, not why it
  failed. Read the base log in the page.
* The demo is model-written code run with your privileges, like the tests.
* Videos are not checked for content; screenshot comparison is byte equality only.
