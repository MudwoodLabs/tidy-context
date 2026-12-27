# tidy-context

Unofficial and unaffiliated with Anthropic or Microsoft. Command: `fhc`.

Claude Code launched as close as it can be made to Microsoft's
[FreeHand](https://github.com/microsoft/FreeHand) harness: FreeHand's short descriptive prompt, the Bash tool only,
a `[harness]` meter line after every tool call, no automatic compaction, long output capped at 40,000 characters,
and a status line. Optional: FreeHand's editable transcript (`--transcript`, through a local proxy), a finish
check that sends the model back to work when it fails (`--done`), and handoff to a fresh context (headless). It is **not** FreeHand: it is Claude Code, so it runs on whatever
Claude Code is signed in with, including a Claude subscription, and keeps Claude Code's permission prompts.
Every model runs this setup by default; `FHC_STOCK_MODELS` names models that should run stock Claude Code instead (see
[Use in any project](#use-in-any-project)).

## Current focus

tidy-context began as the `fhc` launcher. The focus now is **delegation**: one Claude Code session plans, checks and
reports, and hands the coding work to a cheaper setup that can do it.

1. **The main session runs stock Claude Code.** It keeps what needs a decision from you, MCP, the browser, web lookups or
   merging, and it writes the final report.
2. **Work that fits in one prompt, needs only a shell and can be checked by running something goes to `fhc`**, through the
   `fhc-delegate` skill. We use Sonnet 5.6 for well-specified fixes and Opus 5.6 for reviews and work where judgement
   decides the result. What that costs and how it compares: [Measurements](#measurements).
3. **Optional: a small fix with a test that proves it goes to a local model first**, through
   [`fhc-local`](#local-models-first-fhc-local-experimental-off-by-default). If the local model fails, the task goes to
   `fhc`. This step is experimental and off by default.
4. **The main session checks what comes back**: it reads the diff and runs the tests again itself.

`fhc` also works on its own, as a launcher for interactive or headless sessions ([Use in any project](#use-in-any-project)).

## Install (once per machine)

Requires `claude` (Claude Code), `python3` and `git`. macOS or Linux (Windows: WSL).

```bash
git clone https://github.com/MudwoodLabs/tidy-context.git ~/tools/tidy-context
~/tools/tidy-context/tools/fhc-update --links    # ~/.local/bin on PATH
```

That links `fhc`, `fhc-undo`, `fhc-history`, `fhc-update` and `fhc-local` into `~/.local/bin`, and the `fhc-delegate` skill
(`skills/fhc-delegate/`) into `~/.claude/skills/`, all pointing into the clone: one copy per machine, nothing to
edit by hand. An existing real `~/.claude/skills/fhc-delegate` folder is moved to `~/.cache/fhc/old-skill-TIME`.

Keeping private details out: this repo is public. `tools/check-private.py` refuses real home paths, private IP
addresses, email addresses, credentials and the entries of a private list (names, machine and project names; never
committed). It runs as a git hook before every commit in a clone set up by `fhc-update` (list in
`~/.config/tidy-context/private-patterns`) and as the required `scan` check on every PR (list in the
`PRIVATE_PATTERNS` repository secret), which also scans the PR title and description and runs gitleaks. Its output
names where a hit is, never the matched text.

To update later, run `fhc-update`: it pulls main (fast-forward only; it refuses over local changes or another
branch), prints the new commits and remakes the links. Sessions already running keep the old version until restarted.

`fhc-undo` restores the project to how it was at the start or end of any turn. Snapshots are **off by default**
(`FHC_SNAPSHOT=1` turns them on): `fhc-undo restore` is experimental and being redesigned, because review found
cases where it can lose or mangle files (see "Status" in the doc). `fhc-undo list` and `diff` are safe. `fhc-history WORDS` searches past sessions, fhc and stock alike. Details,
limits and settings: [docs/undo-and-history.md](docs/undo-and-history.md).

### Delegation hooks for stock Claude Code (`hooks/claude-code/`)

`fhc-update --links` also installs four Claude Code hooks that push delegable work toward the `fhc-delegate` skill,
and a weekly audit. `FHC_NO_CLAUDE_HOOKS=1 fhc-update --links` skips this step.

| Hook (event) | What it does in a directory in scope |
|---|---|
| `fhc-delegate-guard.sh` (PreToolUse, Bash) | refuses a test run (pytest, npm test, vitest, ...) and says to hand it to fhc; `FHC_ARM=stock CMD` runs it anyway. It does not look at quoting, so `fhc-local --check 'cd a && pytest'` needs that prefix too |
| `fhc-nudge-counter.sh` (PostToolUse) | counts hands-on calls (Bash, Read, Grep, Glob); a reminder, never a block, every 9 calls without an fhc run (`FHC_NUDGE_THRESHOLD`). Only a command that launches fhc (`fhc ... -p` or `fhc-sub`), or a call of `fhc-local` whose output says that a local model worked on the task, restarts the count; a mention (quoted, or in a file name), `fhc --help`, loading the skill, or `fhc-local` when it is off or busy does not. Claude Code runs no such hook for a failed command, so an `fhc-local` run that exits 1 (not fixed) normally does not restart it either |
| `fhc-nudge-stop.sh` (Stop) | blocks the end of a turn once, when it made 3 or more hands-on calls (`FHC_NUDGE_STOP_MIN`) and has no `Ran on:` line, or posted a report without one, or made 8 or more (`FHC_NUDGE_WHY_MIN`) with no fhc launch seen and its last `Ran on:` line says stock with a `why:` in which it recognises none of the known reasons (list at the top of the script; "browser" needs a browser tool call in the turn). The last rule is off when the mode is `stock` |
| `fhc-delegate-reminder.sh` (SessionStart) | one line of context: delegable work goes through the skill |

**The hooks need `bash` (macOS's own 3.2 works), `jq` and, for the counter and the Stop hook, `flock`.** macOS ships no
`flock`: install one (for example `brew install flock`). Without it the counter does nothing, silently, and the Stop hook
only checks posted reports. All four also look for tools in `/opt/homebrew/bin` and `/usr/local/bin`, after the `PATH` Claude
Code gives them.

**Scope is on by default**: every directory under your home folder, except prefixes in
`~/.config/fhc-delegate/exempt-paths` (created with `~/.claude`, `~/.config`, `~/.cache`, `~/.local`, `/tmp`).
Repos listed in `guarded-repos` (GitHub `owner/name` of the origin) and prefixes in `guarded-paths` are in scope
wherever they are, even under an exempt prefix. A line `~` in `exempt-paths` turns the default off, leaving only the
two lists. Nothing outside your home folder is in scope unless listed. Inside an fhc run (`FHC_RUN_DIR` set) the hooks
do nothing; any error makes them do nothing (fail open), and a Stop is never blocked twice in a row. The three lists
are created from the `.example` files only when absent and never overwritten. The hooks are added to
`~/.claude/settings.json` only when no hook there names the file yet; the old file is saved as
`settings.json.bak-fhc-TIME` first, and no other entry is changed. Old real files in `~/.claude/hooks` with the same
names are moved to `~/.cache/fhc/old-hooks-TIME/`.

`fhc-audit` (linked into `~/.local/bin`) reads the transcripts modified in the last 7 days and the delegation log,
and writes `~/.local/share/fhc-delegate/audit-DATE.md`: per session, hands-on calls, fhc runs, Agent calls and
`Ran on:` lines, flagging sessions with 30 or more hands-on calls and no fhc run. It exits 1 when it read no
transcript. On Linux the weekly timer (Monday 08:00) is copied to `~/.config/systemd/user` but not enabled:
`systemctl --user daemon-reload && systemctl --user enable --now fhc-audit.timer`.

To remove: delete the four entries from `~/.claude/settings.json` (or restore the backup), the links in
`~/.claude/hooks`, and `systemctl --user disable --now fhc-audit.timer`.

## Use in any project

```bash
cd ~/code/some-project
fhc                                  # interactive session in this project
fhc -c                               # continue the last session here
fhc -p "fix the failing test"        # headless
fhc --model opus                     # any claude flag passes through
fhc --transcript -p "task"           # FreeHand's editable transcript, through the local proxy
fhc --done "make test" -p "fix the failing test"   # rerun until `make test` passes (3 runs of the check at most)
fhc --deadline 17:30 -p "task"       # the meter shows the time left until 17:30 (not enforced)
fhc --max-minutes 45 -p "task"       # the same, 45 minutes from now
fhc --see -p "check shot.png"        # the Read tool too, for images only
fhc --delegate --max-budget-usd 2 -p "task"   # $2 shared by this session and its fhc-sub sub-sessions
# inside a session (the model runs these from Bash):
fhc job start -- 'make test'         # a tracked background job, output to a log in the run directory
fhc job list                         # this run's jobs and their state
fhc --wait 100                       # return when a tracked job or sub-session ends, or after 100 s
fhc mcp list                         # your configured MCP servers (nothing started)
fhc mcp list myserver               # one server's tools and their arguments
fhc mcp call myserver TOOL '{"a": 1}'   # call one tool; its tools are never loaded into the session
```

**Only the newest model of each family runs.** An older `claude-*` id is swapped for the newest one of its family,
with one line on stderr: `--model claude-fable-5-1` runs `claude-fable-5-2`, `--model claude-sonnet-5` runs
`claude-sonnet-5-6` (a `[1m]` suffix is kept). The newest ids are listed in `hooks/newest_models.py` (from
Anthropic's models overview, read 2026-12-21); newer ones found by `fhc-model-check` win over that list. Aliases (`fable`, `opus`, `sonnet`, `haiku`) pass through unchanged:
on the Anthropic API Claude Code resolves them to the newest model it knows. That needs a recent Claude Code: 2.1.310
runs `opus` as Opus 5.5 and caps `claude-opus-5-6` at a 200k context (add `[1m]` for the full window); 2.1.354 is the
first version that knows Opus 5.6 and Sonnet 5.6. Bedrock ids (`anthropic.claude-…`) are
not rewritten, and only an explicit `--model` is swapped, not `--fallback-model`, a model from settings,
`ANTHROPIC_MODEL` or `/model`. `fhc-sub --model` swaps the same way.

**`fhc-model-check` keeps those names current** (npm installs of Claude Code). It installs the latest Claude Code in a
throwaway folder, makes one small real call per name (`haiku`, `sonnet`, `opus`, `fable`), and only then updates the real
install, putting the old version back if a call fails afterwards. An update that would make a name run a model with a
higher list price waits for `fhc-model-check --approve VERSION`. New Claude Code sessions are told about a held or
failed update, or a check that has not run for 3 days. Try it with `fhc-model-check --dry-run`; turn on the daily run
(Linux) with `systemctl --user daemon-reload && systemctl --user enable --now fhc-model-check.timer`. To pause it, write
`YYYY-MM-DD reason` to `~/.config/fhc-delegate/model-check-hold`.

**Every model runs the FreeHand setup by default, Sonnet included.** To run some models as stock Claude Code instead,
list them in `FHC_STOCK_MODELS` (default: none). `FHC_STOCK_MODELS=sonnet`, the default until 2026-12-22, covers
`--model sonnet`, `sonnet[1m]`, a `claude-sonnet-*` id with or without a `[1m]` suffix, and `opusplan` (which runs
Sonnet outside plan mode). For a listed model fhc runs Claude Code with its own system prompt and tools, and says so in
one line on stderr. It keeps your `--settings`, the status line, the session-id hook, undo snapshots (with
`FHC_SNAPSHOT=1`), the MCP stripping, `--done` and the headless handoff (their paragraphs go in with
`--append-system-prompt`); `--transcript`, `--delegate` and `--see` are ignored with a note.

Without `--model`, fhc looks for the model Claude Code would start with, in Claude Code's order: `ANTHROPIC_MODEL`,
then the `"model"` key of managed settings, your last `--settings`, `.claude/settings.local.json` and
`.claude/settings.json` in the start folder, then `~/.claude/settings.json` (or under `$CLAUDE_CONFIG_DIR`), as
`--setting-sources` allows. When it finds one it prints one line on stderr naming the model, where it came from and
the outcome (`running stock Claude Code` or `keeping the FreeHand setup`); with no model anywhere it uses the
FreeHand setup and prints nothing. Not seen: `/model` during a session, and an `ANTHROPIC_MODEL` set in a settings
file's `"env"` block. Each run's folder under `~/.cache/fhc/runs/` has a `setup` file with one line, `stock MODEL` or
`freehand MODEL` (`freehand` alone when no model was found), so you can check afterwards which setup a run used.

Why Sonnet was an exception before: FreeHand's README (github.com/microsoft/FreeHand, lines 182-184) reports Claude
Sonnet 5.5 at 41.6% on Terminal-Bench 4 in Claude Code and 34.9% in FreeHand, and Sonnet 5.5 also passed less often
under fhc on one of our own tasks. Sonnet 5.6 shows no such gap: it passed 78 of 100 runs under fhc and 75 of 100 under
stock Claude Code, and cost 47% less under fhc. See [Measurements](#measurements).

**On Claude Code before 2.1.354, the alias `sonnet` still runs Sonnet 5.5.** There, use the full id
(`--model claude-sonnet-5-6`) or set `FHC_STOCK_MODELS=sonnet`.

### In the VS Code chat panel (untested on a real VS Code)

The Claude Code extension's `claudeCode.claudeProcessWrapper` setting chooses the program its chat panel starts.
Point it at `tools/fhc-vscode` (an absolute path; `~` is not expanded) in VS Code's user `settings.json`:

```json
"claudeCode.claudeProcessWrapper": "/Users/YOU/tools/tidy-context/tools/fhc-vscode"
```

Reload the window and open a new conversation. The wrapper runs fhc with the extension's own bundled `claude`,
drops the extension's `--system-prompt` and `--tools` (they would replace fhc's), and treats the panel as a person's
session (no handoff, no finish-check loop). Each launch is logged to `~/.cache/fhc/vscode/launches.jsonl`
(arguments only). To go back to plain Claude Code, delete the setting, or start VS Code with `FHC_VSCODE_OFF=1`.
Checked here only by imitating the panel's launch (stream-json on stdin, `--print`, the extension's own
`--system-prompt`/`--tools`): the session had only Bash and printed the meter line. Not checked: the real
extension, its permission prompts, `/` commands and history list, and whether the panel passes `--model` (if it
passes a model listed in `FHC_STOCK_MODELS`, the panel runs stock Claude Code, as above).

fhc's own flags (`--transcript`, `--done CMD`, `--done-tries N`, `--delegate`, `--see`, `--deadline HH:MM`,
`--max-minutes N`, each value flag also as `--flag=VALUE`) are removed before the rest goes to
`claude` unchanged. They may appear anywhere before a `--`; fhc's own `--session-id` is also put before a `--`.

Your `--settings` (a file or inline JSON, `--settings X` or `--settings=X`) is not passed on as it is: Claude Code
keeps only the last `--settings`, which would drop fhc's hooks and limits. As in Claude Code, only your LAST
`--settings` counts; earlier ones are ignored whole (combining them could widen your permissions). fhc merges that
one with its own into the one `--settings` it passes (`hooks/fhc_settings.py`): your keys win (your
`bashOutputMaxChars`, `statusLine`, `model`, `permissions`, ...), and `hooks` are concatenated per event, yours
first, fhc's (session id, meter, and undo snapshots when `FHC_SNAPSHOT=1`) always added. If your settings set
`disableAllHooks`, fhc's hooks stop too and fhc says so. Your permission rules reach Claude Code unchanged. A
missing file or bad JSON stops fhc with exit 2.

Nothing is added to the project. `fhc` reads each `AGENTS.md` from the filesystem root down to the current directory and
puts them in the system prompt, as FreeHand does. Claude Code loads the rest itself even under `--system-prompt`
(measured on 2.1.310): `~/.claude/CLAUDE.md`, auto-memory and the project's `CLAUDE.md` / `.claude/CLAUDE.md` /
`CLAUDE.local.md`, so fhc does not add them again and they count toward your context as in plain `claude`. A
directory with both `AGENTS.md` and `CLAUDE.md` sends both. Per-run files go to
`~/.cache/fhc/runs/<time>-<pid>/`: `session_id`, `sessions.tsv` (each session run: time, id, exit code),
`checks.tsv` and `check-N.log` (finish checks: time, run, session, exit code, output), `handoffs.tsv` and
`handoff-N.md` (time, from, to, note bytes, note), and with the proxy `transcript.json` and `proxy.log`. The run
directory is created mode 0700; the proxy writes its files (transcript, proxy log, per-session state in
`~/.cache/fhc/sessions/`) mode 0600.

### Finish check: `--done "CMD"`

The prompt ends with a paragraph naming the command. After `claude` exits, fhc runs `bash -c CMD` in the starting
directory (stdin `/dev/null`, output to `check-N.log`).

- Headless (`-p`): if it fails, fhc resumes the same session (`claude --resume <id>`, same other flags) with a
  message holding the command, its exit code, "attempt k of N" and the last 60 lines of output, then checks again.
  `--done-tries N` (default 3) is how many times the check runs in all, so at most N−1 resumes. fhc exits 0 when the
  check passes, otherwise with the check's last exit code. If `claude` itself exits non-zero, fhc stops there.
- Interactive: the check runs once after you leave the session; fhc prints the result and the command to resume,
  and does not resume by itself.
- Session id: fhc passes `--session-id <new uuid>` unless you pass `-c`, `-r`/`--resume`, `--session-id` or
  similar; a SessionStart hook records the id Claude Code actually uses (Claude Code 2.1.340 refuses
  `--session-id` with `--resume`/`--continue` unless `--fork-session` is also given, so the hook is how fhc learns
  the id after `-c`).
- Every session run prints its own output, so with `--output-format json` a resumed run prints one JSON object per
  session, one after another.

### Deadline: `--deadline HH:MM` / `--max-minutes N`

A countdown, not a limit: nothing stops the session. `--deadline 17:30` is a local time today (tomorrow if it has
passed); `--max-minutes 45` counts from when fhc starts; giving both is an error (exit 2, as is a bad value). fhc
exports the deadline as `FHC_DEADLINE` (epoch seconds), the [harness] meter (hook or proxy) ends with
`| 12 min left` or `| deadline passed 3 min ago`, and one sentence at the very end of the prompt says the session
has a deadline. Sub-sessions (`fhc-sub`) and fhc runs started inside the session inherit `FHC_DEADLINE`; if such a
run is given its own deadline, the earlier one wins. It has no effect for models in `FHC_STOCK_MODELS` (none by
default; stock Claude Code has no meter); fhc says so on stderr when you pass the flag there.

### Background jobs: `fhc job start`, `fhc --wait`

The model used to start long commands with `cmd > log 2>&1 &` and poll them with sleep loops. With `FHC_JOBS=1`, in
the FreeHand setup the prompt has one paragraph (always the same, so it stays in the cached prefix) telling it to
start them with
`fhc job start [--name N] [--log FILE] -- CMD...` instead (one CMD argument runs with `bash -c`) and to wait with
`fhc --wait [SECONDS]` (default 100, capped at 600; past Claude Code's 2-minute default Bash timeout the model has to
raise the Bash call's timeout). The [harness] meter (hook or proxy) then appends `| running: N` while jobs run and,
once per job, `| ended: job 1 \`make test\` exit 2 (1m 05s)` on the first line after it ends; fhc-sub
sub-sessions show the same way (`| ended: sub haiku exit 0 (42s)`). `fhc --wait` returns as soon as one ends (or one
that ended has not been reported yet), printing its exit code and log, or after the time passes, or at once when
nothing tracked is running; exit 0 in each case. Outside an fhc session (no `FHC_RUN_DIR`) both commands exit 2.
The paragraph is opt-in because one added prompt sentence changed Haiku's pass rate on a bench task (13/20 to 4/20 on bigrepo, 2026-12-16); it has not been A/B tested. The commands work without it. Only jobs started through `fhc job start` and fhc-sub sub-sessions are tracked: fhc cannot see `cmd &` jobs in
Claude Code's shell. Files: `jobs.jsonl` (start and end rows), `job-N.log` and `jobs-told` in the run directory;
code in `hooks/jobs.py`. fhc puts its own directory first on the session's PATH so `fhc` resolves to itself.
With no jobs and no sub-sessions the meter line is unchanged.

### MCP servers from Bash: `fhc mcp list`, `fhc mcp call`

fhc keeps MCP tools out of its sessions (see `FHC_MCP` below: their schemas are re-sent with every request).
`fhc mcp` reaches the same servers from Bash instead (`tools/fhc-mcp`, python3 stdlib):
`fhc mcp list` prints the configured servers without starting any; `fhc mcp list SERVER` starts it and prints its
tools with their arguments; `fhc mcp call SERVER TOOL ['{json}']` calls one tool and prints its result. Each command
starts the server, does the MCP handshake (protocol `2025-06-18`), sends one request and stops the server's whole
process group; no daemon, so a server that keeps state (a browser) starts fresh every time. Options: `--timeout S`
(default 30), `--max-chars N` (default `FHC_OUTPUT_MAX_CHARS`, else `BASH_MAX_OUTPUT_LENGTH`, else 40,000; the full
output goes to a file), `--mcp-config FILE` (repeatable), `--json`. Text blocks are printed; images, audio and
binary resources are saved to files (under the run directory in a session) and their paths printed. Exit codes: 0
done, 1 the tool returned `isError`, 2 usage, configuration or a deny rule, 3 the server failed or timed out.

- **Servers** come from where Claude Code reads them: `~/.claude.json` (user `mcpServers`, then the
  `projects[<folder>]` entry for this folder or its nearest listed parent), the nearest `.mcp.json` (only servers
  approved as Claude Code approves them: `enableAllProjectMcpServers` / `enabledMcpjsonServers`, minus
  `disabledMcpjsonServers`; the project's own `.claude/settings*.json` counts only once the folder is trusted), then
  `--mcp-config FILE`. Precedence: `--mcp-config` > local > project > user. `${VAR}` and `${VAR:-default}` are
  expanded. Transports: stdio, and streamable HTTP (`"type": "http"`) without OAuth (a server that answers 401
  needs Claude Code itself). The older `sse` transport is not supported.
- **Permissions.** Claude Code's MCP permission rules do not apply to this command: to Claude Code it is a Bash
  command. fhc applies the deny side itself: a `permissions.deny` or `permissions.ask` rule (an ask refuses: there
  is nobody to ask) of the form `mcp__*`, `mcp__SERVER`, `mcp__SERVER__*` or `mcp__SERVER__TOOL` in managed
  settings, `~/.claude/settings*.json`, the project's `.claude/settings*.json` or the session's `--settings`
  refuses the call (exit 2) before the server starts. Allow rules are not read; your Bash rules still decide whether
  the model may run `fhc mcp` at all.
- **Secrets.** Only commands already in your configuration run. `list` shows env and header names, never values,
  and any configured env or header value (4+ characters) found in a server's output or stderr is printed as
  `[redacted]`.
- **Prompt.** With `FHC_MCP_PROMPT=1`, in the FreeHand setup, when at least one approved server is configured for
  the folder and `FHC_MCP` is not 1, the prompt gets one fixed sentence (no server names) naming `fhc mcp list` and
  `fhc mcp call`. Opt-in because it is not A/B tested; see the note on prompt sentences under background jobs.

### Handoff (headless only)

In `-p` runs the prompt says: to continue in a fresh context, write a self-contained note to `$FHC_HANDOFF` and end
the turn. If that file is non-empty when `claude` exits, fhc moves it to `handoff-N.md` and starts a new session
(new `--session-id`, same flags without the original prompt, without `-c`/`--resume` and without the flags that need
`--resume`) whose only message is the
note, sent on stdin. A `--done` check applies to the last session. At most `FHC_MAX_HANDOFFS` (default 5) per fhc
run; past that the note is kept but not started. Interactive sessions get neither the paragraph nor `$FHC_HANDOFF`
(there `/clear` does the same job, and fhc does not stop a running session from a hook).

### Looking at images: `--see` (opt-in)

With only Bash the model cannot see an image (a screenshot from `tools/fhc-prove`, say). `fhc --see` (or
`FHC_SEE=1`) passes `--tools "Bash,Read"` instead of `--tools "Bash"`, registers `hooks/read_images_only.py` as a
PreToolUse hook on Read (with `"onFailure": "block"`, so a hook that fails to start, crashes or times out blocks the
Read), and adds one prompt paragraph after "Tool: Bash." saying Read is for png, jpg, gif and webp files only. The
hook denies every other Read (by extension and by the file's first bytes), so source files are still read with
Bash; without `--see` the prompt and tools are unchanged. Since the hook is all that limits Read, `--see` refuses to
start (exit 2) when `disableAllHooks` is set in your `--settings` or in any settings file Claude Code reads, or
`allowManagedHooksOnly` in managed settings. Another hook of yours that returns `allow` for Read does not override
the deny (Claude Code's hook docs: deny > defer > ask > allow; also tried live once). Not a security boundary: the
model can read any file with Bash anyway; this only keeps Read to images. No effect with a stock model
(`FHC_STOCK_MODELS`, which has Read already); a `--delegate` sub-session does not get it.

### Nested commands and deny rules (on when you have Bash deny rules)

Claude Code applies a deny rule such as `Bash(curl:*)` to the command line it is given, but not to a command inside
`bash -c "..."`, `sh -c '...'` or `eval "..."`. Probe on Claude Code 2.1.310 (`claude --version`), 2026-12-16, model
haiku, settings `{"permissions": {"allow": ["Bash"], "deny": ["Bash(curl:*)", "Bash(rm -rf:*)"]}}`, one Bash call
per command, results read from the session transcript (JSONL):

| Command | stock `claude -p` | `fhc -p` without the hook | `fhc -p` with `hooks/deny_nested.py` |
|---|---|---|---|
| (a) `curl --version` | denied | denied | denied (by the hook) |
| (b) `bash -c "curl --version"` | **ran** | **ran** | denied |
| (c) `sh -c 'curl --version'` | **ran** | **ran** | denied |
| (d) `eval "curl --version"` | **ran** | **ran** | denied |
| (e) `python3 -c "import subprocess; subprocess.run(['curl','--version'])"` | ran | ran | ran (not covered) |
| (f) `echo ok && curl --version` | denied | denied | denied (by the hook) |
| (g) `env curl --version` | denied | denied | denied (by the hook) |
| (h) `$(echo curl) --version` | ran | ran | ran (not covered) |

Claude Code's message was "Permission to use Bash with command ... has been denied."; the hook's is "Your deny rule
Bash(curl:*) matches `curl --version` inside bash -c. ...". The hook runs before Claude Code's own check, so it
answers (a), (f) and (g) too.

So when any Bash deny rule is in force at launch (`--disallowedTools`, your `--settings`, or a settings file Claude
Code reads), fhc registers `hooks/deny_nested.py` as a PreToolUse hook on Bash, with `"onFailure": "block"`, for
stock models too. It applies your Bash rules to: each command of a list or pipeline (`;` `&` `&&` `|` `||`, new
lines, `( )`, `if`/`then`/... keywords, `NAME=value` prefixes); the string of `-c` for bash, sh, zsh, dash and ksh
(also `-lc` and the like); the arguments of `eval`; the command after `env` (and the string of `env -S`); each of
these inside the others, up to 8 levels; a command word by its basename too (`/usr/bin/curl`). Heredoc bodies are
data and are skipped. It only denies: it never answers "allow" and never changes the command; a nested command it
cannot split into words (an unbalanced quote, deeper than 8 levels) is denied, any other unsplittable command is
left to Claude Code. On by default because it acts only where your own deny rules already say no; `FHC_DENY_NESTED=0`
turns it off. The rules are read once at launch: a rule added to a settings file during the session is not seen.

**A speed bump, not a sandbox.** Not covered: command substitution (`$(...)`, backticks), inline interpreter code
(`python3 -c`, `node -e`, ...), a script written to a file and then run, wrappers other than `env` (`sudo`, `xargs`,
`nohup`, `timeout`, ...), variables, aliases and functions. A model that wants to get round a deny rule can.

### Sub-sessions: `--delegate` (opt-in)

fhc has no Agent tool, so the model cannot hand work to another model. `fhc --delegate` (or `FHC_DELEGATE=1`)
adds four sentences of facts to the prompt (`prompt-delegate.md`): the model can run
`fhc-sub --model haiku|sonnet|opus "task"` (task as arguments or on stdin), the sub-session starts with no context,
works in the same project directory with the session's permission flags and settings (not a sandbox: running
`fhc-sub` is equivalent to running claude), prints its final answer, and pays for its own system prompt. Nothing says
when to use which model. fhc puts `tools/` on the session's `PATH`, so there is nothing to install. A sub-session
whose model is in `FHC_STOCK_MODELS` (none by default) runs stock Claude Code, with its own prompt
and tools (Read, Edit, Write and the rest, under the same permission flags and settings), not the FreeHand setup;
the fourth sentence of the prompt says so. A parent
session that itself runs stock ignores `--delegate`.

- **Not a security boundary.** Allowing the model to run fhc-sub is equivalent to allowing it to run claude: a
  determined model can give a sub-session any permissions your account allows. Use `--delegate` only when the
  session may already run arbitrary commands. Everything fhc-sub reads is written by and readable to the user
  account the model's Bash runs as, so the checks below stop accidents and make forging take deliberate work,
  nothing more. So `fhc --delegate` refuses to start (exit 2, with this explanation) when the session's Bash is
  restricted: plan mode; bypass mode (flag or settings) or `--dangerously-skip-permissions`; any `Bash` deny or
  ask rule, plain or `Bash(...)`; `Bash(...)` allow rules without a plain `Bash`; or a mode that asks
  before Bash (`default`, `manual`, `acceptEdits`, `dontAsk`, or none named) with no plain `Bash` allow rule. It
  reads the permission flags, your `--settings` and Claude Code's settings files (managed, `.claude/settings.local.json`,
  `.claude/settings.json`, `~/.claude/settings.json`, as `--setting-sources` allows). `FHC_DELEGATE_ANYWAY=1` starts
  anyway.
- Permissions: fhc writes the permission flags it was given (`--permission-mode`, `--allowedTools`,
  `--disallowedTools`, `--add-dir`, `--setting-sources`, `--restricted`), plus `--settings` with your last
  settings (`user-settings.json`, mode 0400), to `delegate.json` in the run directory (mode 0400) and exports only
  that file's path and a random token (`FHC_DELEGATE_FILE`, `FHC_DELEGATE_TOKEN`). `fhc-sub` refuses unless the file
  is a regular file of yours with mode 0400 and the token matches; it reads no permissions from the environment.
  It passes exactly those flags to `fhc -p` for the sub, so the sub has the parent's flags and settings. It takes
  no flag but `--model` and adds no permission mode (with none named, the sub's mode comes from the same settings
  as the parent's; headless, anything needing approval is refused); it refuses to run at all if the parent has
  `bypassPermissions` or `--dangerously-skip-permissions`. A mode changed by hand during an interactive session is
  not seen; the sub gets the launch flags.
- One level: the sub runs with `FHC_DELEGATE_DEPTH=1` and gets no `--delegate`; `fhc-sub` refuses when that is set,
  when the delegate file is not a parent's (`depth` 0), or when an `fhc-sub` process is among its ancestors
  (`/proc` on Linux, `ps` elsewhere).
- The sub runs in the parent's starting directory with `FHC_SNAPSHOT=0`, no `--transcript`, no `--see`, and the API base URL
  the parent had before its own proxy (so a usage-logging proxy in front counts sub calls). It is stopped after `FHC_SUB_TIMEOUT` seconds (default 900): SIGTERM
  to its process group, then SIGKILL to whatever is left of the group after 5 s (a child that ignores SIGTERM too).
- Output: the result text on stdout, `[sub] model … cost $… turns … time … setup fhc|stock` on stderr, and a row in
  `<run dir>/sub-usage.jsonl` (model, `setup`, usage, Claude Code's `total_cost_usd`, `cost_usd` priced with the meter's
  `usage_cost()` from the sub's session JSONL, `cost_source`, turns, duration, session ids). The meter line adds
  `| subs N $S, total $T`.
- Shared budget: when the parent has `--max-budget-usd X` (a claude flag fhc passes on unchanged) or
  `FHC_BUDGET_USD=X` (with both, the smaller), fhc exports `FHC_BUDGET_USD` and `FHC_BUDGET_DIR` (its run
  directory). Before each sub, `fhc-sub` computes what is left: X minus this run's sessions (priced from their
  session JSONLs with `usage_cost()`, as the meter does) and the subs in `sub-usage.jsonl`. Nothing left: it says
  so on stdout and stderr, starts nothing and exits 2. Otherwise the sub gets `--max-budget-usd <left>` (rounded
  down to 4 decimals), or `fhc-sub --max-budget-usd D` when D is smaller. The meter adds `| budget $X, $R left`.
  Limits: Claude Code enforces `--max-budget-usd` only in print mode and only on the session's own calls, so an
  interactive parent is not stopped by it; two subs started at the same moment both see the same amount left (it
  is checked, not reserved); a session JSONL that cannot be found or a model without a price counts as $0.
  No budget set: nothing is exported and the sub's arguments and the meter are unchanged.
- Limits: the model's Bash call has Claude Code's own timeout (2 minutes unless the model asks for more), which
  may cut a long sub-session short (not tested); `fhc-sub` stops the sub on SIGTERM/SIGINT/SIGHUP, but not if it
  is killed with SIGKILL. With handoffs, sub costs are counted per parent session.

Settings (environment variables):

| variable | default | effect |
|---|---|---|
| `FHC_STOCK_MODELS` | none | models (spaces or commas) that run stock Claude Code instead of the FreeHand setup: no `--system-prompt`, no `--tools Bash`, no meter hook, no fhc Bash output cap (`BASH_MAX_OUTPUT_LENGTH`, `bashOutputMaxChars`), no `DISABLE_AUTO_COMPACT`. An alias (`haiku`, `sonnet`, `opus`) also matches `claude-*` ids of that family; a full `claude-*` id matches only itself; case is ignored; one trailing `[...]` suffix (`[1m]`) is ignored; `opusplan` counts as `sonnet`. Read from the last `--model`; without one, from `ANTHROPIC_MODEL` or a settings `"model"` (said on stderr). The decision is in the run's `setup` file. Unset or empty: no model. Reason for the default: [Measurements](#measurements) |
| `FHC_COMPACT=1` | off | keep Claude Code's automatic compaction (FreeHand's default is off). FreeHand setup only: stock models keep compaction anyway |
| `FHC_MCP=1` | off | load your MCP servers' tools. Off by default (fhc passes `--strict-mcp-config`, plus `--no-chrome --disallowedTools "mcp__*"`, since some servers survive `--strict-mcp-config` (Chrome, the VS Code panel's, plugin servers). With `--mcp-config` only Chrome's tools are denied; `--chrome` keeps Chrome): FreeHand has none, and Claude Code's `--tools` does not remove them; on one machine they were 181 tools, about 70K tokens on every request (Claude Code's `/context`). Servers named with `--mcp-config` load either way |
| `FHC_MCP_PROMPT=1` | off | add the prompt sentence about `fhc mcp` (only when an MCP server is configured for the folder) |
| `FHC_DENY_NESTED=0` | on | turn off `hooks/deny_nested.py`, which applies your `Bash(...)` deny rules to commands nested in `bash -c`, `sh -c`, `eval`, `env` and command lists (registered only when a Bash deny rule is in force; see "Nested commands and deny rules") |
| `FHC_TRANSCRIPT=1` | off | same as `--transcript`: run the proxy with the editable transcript |
| `FHC_SEE=1` | off | same as `--see`: the Read tool, limited to images |
| `FHC_NO_PROXY=1` | off | never start the proxy, even for `--transcript` or `FHC_USAGE_LOG` (no proxy is already the default) |
| `FHC_USAGE_LOG=FILE` | off | log every API call's usage; without `--transcript` this starts the proxy in pass-through mode (changes nothing) |
| `FHC_MAX_HANDOFFS=N` | 5 | cap on handoffs in one fhc run (a whole number; anything else: exit 2) |
| `FHC_TRIM_BUDGET=N` | off | with `--transcript`: also shorten old long tool results once tool output passes N chars (a whole number, else exit 2) |
| `FHC_TRIM_NUDGE_TOKENS=N` | 150000 | with `--transcript`: past N tokens of context, the meter line asks the model to shorten old tool output in its transcript; `0` turns it off (not in FreeHand; a whole number, else exit 2) |
| `FHC_OUTPUT_MAX_CHARS` | 40000 | FreeHand setup only: cap on one Bash call's output (Claude Code saves the rest to a file and gives the model its path); a whole number ≥ 1, else exit 2; a `bashOutputMaxChars` in your `--settings` wins |
| `FHC_DELEGATE=1` | off | same as `--delegate` |
| `FHC_SUB_TIMEOUT` | 900 | with `--delegate`: seconds before `fhc-sub` stops a sub-session |
| `FHC_BUDGET_USD` | unset | a spend budget shared by the session and its `fhc-sub` sub-sessions (see Sub-sessions) |
| `FHC_DELEGATE_ANYWAY=1` | off | with `--delegate`: start even though the session's Bash is restricted (see above) |

### Local models first: `fhc-local` (experimental, off by default)

`fhc-local` gives a small fix to a local OpenAI-compatible server (for example llama-server) before Claude sees it. It is off
unless you turn it on, and **it is experimental**. What was
tried (2026-12-22, one run each): six small past bug fixes from two Python projects, 6 to 37 changed lines in the original fix, each
redone from its regression test. A 35B model (Qwen4-35B-A3B, Q5 quantization) passed the check on its first try on all
six, in 1 to 4 minutes each including loading the model. An independent review of the six diffs would merge all of
them, four only after small edits: a missed short input, a hidden error cause, comments that claim more than the code
does. On 2026-12-23 the same six fixes were run once more with a smaller quantization (Q4) of the same model on another
server program: all six passed on the first try again, and a review of four of those diffs would merge each after small
edits. The step to a second model was run once. Larger fixes, other languages and the saving were not measured.

```bash
fhc-local --status                                  # on or off, why, the tier names; runs the gate, no model server
fhc-local --check 'python3 -m unittest tests.test_x' --protect tests/test_x.py < task.md
```

The models ("tiers") are tried in the configured order, each up to `tries` times, until the check passes. fhc-local
never calls Claude itself. It needs Linux with [bubblewrap](https://github.com/containers/bubblewrap), and a clean
**linked** git worktree (`git worktree add`), never a main checkout. A check that already passes is refused.

**The model never touches your worktree.** Each try gets a private copy of the tracked files, as they are in your
checkout. Afterwards its changes are collected by comparing that copy with the originals, and the check runs in a
fresh copy that has exactly those changes, so what is checked is what you get. Only after a pass, and only if your
worktree is still clean and at the same commit, are the changes written to it: all of them, or on an error or a
signal none. Each file is checked again just before it is written. If you save one while that happens, the files
already written are put back, your edit stays, and a file you changed after it was written is left as it is and named.
(An edit that lands between that last check and the write itself can still be lost.) The changes are left **unstaged**
(new files untracked) and HEAD does not move. A run that stops before the write only reads your worktree.

Not taken over, and named in the output (the first 10): changes to `--protect` paths (relative to the worktree), to
`.gitattributes`, `.gitmodules` and `.gitignore` files, `.git` entries, symlinks that lead out of the tree, anything
that is not a file or symlink, file contents over 10 MB, and new files that your ignore rules ignore. A tracked file
that is gone is taken for a rename to such a name, and stays, when it is not empty, no new file that is delivered has
its content, and a new file that was left out does (one of those keeps one file at most; the same file name is
preferred). A copy that is left out, say in a build folder, can therefore keep a file the model meant to delete. A file
that was renamed **and** edited is not recognised, and at most 500 MB of left-out files are compared, so read the list. Empty folders and modes other than the
executable bit are not taken over either. A try that changes more than 2000 files or 50 MB fails. If an ignored file or
an empty folder of yours is where the fix needs something else, nothing is written and the output names it.

The model's commands and the check run in a sandbox: no network, a cleared environment, the copy writable at your
worktree's path, `/usr` and `/etc` and the configured `ro_binds` read-only, and nothing else of your home folder, your
real worktree or the main repository's git data. **Ignored and untracked files are not in the copy**: an environment
the check needs (a virtualenv, `node_modules`) has to lie outside the worktree and be named in `ro_binds`.

| Exit status | |
|---|---|
| 0 | fixed: the change is in the worktree |
| 1 | not fixed, no tier available, the worktree was changed during the run, or something ignored is in the way (the diff is saved); nothing was written |
| 2 | usage or setup error |
| 3 | off (also: the gate refused), or another run is going on |
| 4 | the run did not finish: an internal error or a signal. Nothing was written, or it was put back; if that failed, the output says so |

`~/.config/fhc-delegate/local.json` (or `$FHC_LOCAL_CONFIG`); `FHC_LOCAL=1` or `0` overrides `enabled` for one run:

```json
{
  "enabled": true,
  "tiers": [
    {"name": "model-a", "url": "http://127.0.0.1:8081", "ctx": 32768},
    {"name": "model-b", "url": "http://127.0.0.1:8082", "ctx": 65536, "tries": 1,
     "start": "my-start-script", "stop": "my-stop-script"}
  ],
  "repos": [
    {"path": "~/code/some-project", "ro_binds": ["/opt/some-venv"], "path_dirs": ["/opt/some-venv/bin"],
     "env": {"SOME_SETTING": "1"}, "init": ""}
  ]
}
```

An optional top-level `gate` lets something outside decide whether local models may be used now, for example a remote
switch, a reservation or a list of allowed repositories: `"gate": "my-gate-script", "gate_timeout": 20`. It is a shell
command, run like `start`: outside the sandbox and from `/`. It gets fhc-local's environment plus
`FHC_LOCAL_WORKTREE`, the real path of `--worktree` (without that option, of the current folder; with `--status`
too). The gate runs before fhc-local checks that this is a git worktree. When local-first is turned on, it runs once
per run, before the check and every tier, also when a server is already up, and `--status` runs it too.
`FHC_LOCAL=1` does not skip it; when `FHC_LOCAL=0` or `enabled` leaves local-first off, it is not run. Exit 0 goes on.
Any other exit, no result within `gate_timeout` seconds (default 20, at most 3600; its process group is killed) or a
command that cannot start means off: `--status` prints `off`, a run exits 3 and writes no result, and the output has
the first line of what the command printed (at most 200 characters).

| Tier field | Default | |
|---|---|---|
| `name`, `url`, `ctx` | required | `ctx` is the server's context size in tokens |
| `tries` | 2 | |
| `max_tokens`, `max_tools` | 8000, 150 | per reply; tool calls per try |
| `wall` | 1800 | seconds per try; also the limit for each run of the check |
| `temperature`, `top_p`, `top_k` | not sent | |
| `start`, `stop`, `start_timeout` | none, none, 300 | shell commands, run on this machine outside the sandbox |

A tier is skipped when its server is busy (`/slots`), answers `/health` with something other than 200 or not at all,
or is down and cannot be started. Only a refused connection counts as down. `start` and `stop` run from `/`. `stop`
runs only for a server this run started, including when the run is interrupted, and it is reported when the server is
not down afterwards. A `start` that exits nonzero is taken to have started nothing, so `stop` is not run for it; if
something answers at the URL all the same, that is reported. If a server disappears during a try, the whole run stops
and no other tier is started. One run at a time per machine (`~/.cache/fhc/local.lock`, or `$FHC_LOCAL_LOCK`). `repos`
entries apply to every worktree of the repository at `path`. Results, diffs, check output and transcripts go to
`~/.cache/fhc/local-runs/` (or `--out`). `diff.patch` applies to HEAD with `git apply`, except to files that git
converts on checkout (a filter such as LFS, `ident`, `working-tree-encoding`); with CRLF checkouts `git apply --cached`
fails too.

Limits: the check runs the model's code, which can do what any code in that process can, so read the diff. Read the
saved `diff.patch`, **before** you run the code or any git command in the worktree: git runs hooks (at `git commit`) and
filters (even at `git diff` or `git status`) outside any sandbox, and if they are scripts of the repository it runs the
model's version of them. The output warns when a delivered file is below `core.hooksPath` (as written or resolved), is
where a tracked link there leads, or has a file name that stands anywhere in a filter, diff or fsmonitor command (so it
can warn without cause). It does not see a script that a hook or command reaches without that name: one it calls in
turn, imports as a module or finds by a pattern. `--protect` the whole test
folder, not only the test file: a new file beside it can shadow it (`t/test_x/__init__.py` over `t/test_x.py`). A command
can write files of up to 1 GiB each; the number of files, the disk space they take together, memory and processes are
not limited. Worktrees with submodules, nested repositories, or files marked `skip-worktree` (sparse checkouts) or
`assume-unchanged` are refused, as is a worktree under `/scratch`. SIGKILL cannot be caught: a server this run started then keeps running, private copies
stay in `~/.cache/fhc/local-work/`, and if it hits while the change is being written, part of it is in the worktree.

## How it works

| piece | file | what it does |
|---|---|---|
| launcher | `fhc` | builds the prompt and settings, runs `claude --system-prompt … --tools Bash --settings …` (stock models: `claude --append-system-prompt … --settings …`), then the finish check and handoff loop |
| newest models | `hooks/newest_models.py` | the newest model id of each family; an older `--model` id is swapped for it (fhc and fhc-sub) |
| model check | `tools/fhc-model-check` | daily: updates Claude Code after a real call per model name, and records what each name ran as |
| stock models | `hooks/stock_models.py` | decides from the model Claude Code would run (`--model`, else `ANTHROPIC_MODEL` or settings) whether this run uses stock Claude Code (`FHC_STOCK_MODELS`) |
| arguments | `hooks/fhc_args.py` | takes fhc's flags and your `--settings` out; finds the prompt words and session flags to drop for a follow-up run |
| settings | `hooks/fhc_settings.py` | merges your `--settings` with fhc's into one file; with `--delegate` the Bash check and the delegate file |
| prompt | `prompt.md`, `prompt-transcript.md`, `hooks/build_prompt.py` | FreeHand's prompt (MIT); the transcript paragraph only with `--transcript`; handoff and finish-check paragraphs; the skills list; the project's instructions |
| budget | `hooks/budget.py` | the family budget: what this run and its sub-sessions spent, what is left for `fhc-sub` and the meter |
| meter | `hooks/meter.py` | PostToolUse hook: the `[harness]` line from the session's own JSONL (default); not registered for stock models |
| session id | `hooks/session_start.py` | SessionStart hook: records the session id for `--done` resumes |
| harness proxy | `hooks/harness_proxy.py` | only with `--transcript` (or `FHC_USAGE_LOG`): localhost proxy set as `ANTHROPIC_BASE_URL`; see below |
| status line | `statusline/statusline.py` | model, context %, time, API-equivalent cost, 5-hour and 7-day usage |

Under `--tools Bash` Claude Code does not load its Skill tool, so the model would not learn which skills exist.
`build_prompt.py` therefore adds a `# Skills` section (not with stock models, where Claude Code lists them): one line
per skill with its name, description (from the SKILL.md frontmatter, cut at 300 characters) and the SKILL.md's
absolute path, which the model reads with `cat` when its task matches. It lists `<dir>/<name>/SKILL.md` from your
skills folder (`$CLAUDE_CONFIG_DIR/skills`, else `~/.claude/skills`) and from each `.claude/skills` between the git
root and the working directory; a project skill wins a name clash. Skills from plugins are not listed.
`FHC_SKILLS=0` leaves the section out.

By default no proxy runs. The meter is a PostToolUse hook: after each tool call it reads the session's JSONL
(Claude Code gives the hook its path), counts each API response once (one response is written as several lines
with the same message id), prices it with the same `usage_cost()` the proxy uses, and returns
`[harness] turn N | context X tokens | total in Y (cached Z) out W | $C API-equivalent | M min elapsed` as
additional context, which the model sees after the tool result. It waits up to 2 s for the response that called the
tool to reach the file; on any error it prints nothing and the tool call goes on. Unlike the proxy's meter it
does not appear after a turn without a tool call (such as your next message).

With `--transcript`, the proxy runs and the hook meter is not registered (one meter only).
The proxy changes only the **messages** of the main conversation. The system prompt, tool definitions, every
header (your sign-in included), every other request and every response pass through unchanged. It:
- writes the context it sends to `transcript.json` after each turn; if the model edits the file, the edited
  version is sent from then on (FreeHand's mechanism); an edit the API rejects falls back to the previous one;
- checks before sending that every tool_result answers a tool_use in the assistant turn just before it and every
  tool_use is answered in the turn just after; if an edited or carried context is not, it drops the orphan
  tool_result blocks, or else uses Claude Code's own messages from the first problem on, and says so in the meter
  line. If the API still answers 400 to a request the proxy changed, the proxy sends Claude Code's own request
  unchanged (after an edit, up to 3 sends in all). If that succeeds, the session starts again from Claude Code's
  history (earlier transcript edits no longer apply) and the next meter line and `proxy.log` say so; if it fails
  too, the edited context is kept. Known open case: an edit that causes a 400 while Claude Code's untrimmed history
  is itself rejected (for example too long) keeps the session on the bad edit, with no note to the model; delete
  the session's file in `~/.cache/fhc/sessions/` (path in `proxy.log`) to clear it;
- refuses any edit that removes or changes content Claude Code injects (`<system-reminder>` text and system-role
  messages), and tells the model why;
- appends the `[harness]` meter line (turn, context, tokens with cached share, API-equivalent cost, time);
- sends `{"type": "image", "path": …}` blocks in the transcript as images.

Claude Code also sends requests FreeHand never has to handle, because FreeHand owns its loop:
- After each turn of an interactive session, Claude Code asks for a prompt suggestion: the same system prompt and
  history plus a `[SUGGESTION MODE: …]` user message (seen in request captures, Claude Code 2.1.310). The proxy
  sends it with the edited context but does not let it become the conversation's state. Before this, the next real
  message no longer matched and the model's edits were dropped without a word. It is recognised by the last
  message only: from the user, text only, starting with Claude Code's whole marker line. A message you type that
  starts with that exact line is taken for the fork too (not counted, not kept); nothing else in the request tells
  them apart.
- If Claude Code's history does change under the edited context (rewind, compaction, a side request this proxy
  does not recognise), the edits are carried onto the new history: messages before the change are kept as sent;
  after it, a message the model edited or removed keeps that edit if Claude Code did not change it, and a trimmed
  tool_result keeps its trim wherever its `tool_use_id` still is. A message the model added, or wrote in place of
  several (a summary), is put back after the message it followed (or before the one it preceded); the messages it
  replaced stay removed. A tool pair the model removed stays removed even if Claude Code later changes it (for
  example clears the old output). Any edit that cannot be carried is named in the next meter line, so the model
  can redo it. `proxy.log` records where the histories first differ.
- `fhc` started inside an `fhc --transcript` session: the outer fhc exports `FHC_PROXY_URL` and
  `FHC_PROXY_UPSTREAM`, and the inner fhc, finding `ANTHROPIC_BASE_URL` set to the outer proxy, sends to the outer
  proxy's upstream instead (or unsets it). Requests that still reach an fhc proxy from another proxy are marked
  `x-fhc-proxied` (only towards a localhost upstream, kept when relayed, so any depth works) and relayed
  unchanged. And the transcript file is only read as an edit by the session that last wrote it (recorded in
  `transcript.json.owner`): when another session's requests reach the proxy, its transcript is not taken for
  this session's edit; the file is rewritten for this session and `proxy.log` says so.
- The proxy listens on 127.0.0.1 only and requires the run's random token as the first path segment of every
  request (`ANTHROPIC_BASE_URL=http://127.0.0.1:PORT/fhc-TOKEN`; Claude Code 2.1.340 keeps the base URL's path).
  Other users and processes on the machine cannot use it without the token; processes started inside the session
  inherit `ANTHROPIC_BASE_URL` and can. A proxy started without `FHC_PROXY_TOKEN` (as a benchmark harness might) checks
  nothing.

### What differs from FreeHand

- The context nudge (`FHC_TRIM_NUDGE_TOKENS`) is not in FreeHand. FreeHand's meter can show the context window
  (its `context_window` setting) but never asks the model to trim (checked in `src/freehand/runtime/agent.py`); the nudge is a note on the meter line, repeated each turn while the context is
  above the threshold. `prompt.md` keeps FreeHand's wording.
- Carrying edits across a changed history and the suggestion-fork handling exist only because Claude Code, not the
  proxy, owns the history.
- The budget trim (`FHC_TRIM_BUDGET`) is off by default, as in FreeHand.

Tests: `python3 -m unittest discover -s tests` (among them, the proxy tests drive its real HTTP handler against a
fake upstream; `tests/test_stock_models.py` covers the stock routing).
CI runs them on every PR and every push to main, on Linux and macOS (`.github/workflows/test.yml`).

## Proof of a fix (`tools/fhc-prove`)

When the model says a fix or feature is done, `fhc-prove` shows it. The model writes a spec,
`.fhc/proof.json` (targeted test, full suite, optionally a command that starts the app with seeded
data and a Playwright demo script), and the tool runs it on throwaway git worktrees of the base and
the change (default: `HEAD` against your working tree; your checkout, index and stash are not touched):

```bash
~/tools/tidy-context/tools/fhc-prove                         # HEAD vs working tree
~/tools/tidy-context/tools/fhc-prove --base main --change HEAD
```

It passes (exit 0) only if the targeted test fails on base and passes on the change, the full suite
passes, and the demo ran on both sides. The result is `.fhc/proof/<time>/index.html`: the verdict,
test logs, and base and change screenshots side by side per step, with a short video of each.
Screenshots must only show seeded or fake data. `fhc --see` lets the model look at the
screenshots with Read (images only, `hooks/read_images_only.py`). Details: `docs/proof.md`.

## Measurements

### fhc vs stock Claude Code, by model

All of these are our own runs, on private code or on tasks we wrote, with each review or task done headless. The harness
and raw runs are not published, so treat the numbers as preliminary. Cost is the API-equivalent list price. "fhc" means
the FreeHand setup.

| Model | Work | Runs per setup | fhc | stock | fhc cost vs stock |
|---|---|---|---|---|---|
| Fable 5.2 | review of 20 commits that introduced a real bug | 20 | 16 found, 3 partly | 16 found, 3 partly | 31% less (with 4 commits with no known defect) |
| Fable 5.2 | review, planted defects | 15 / 13 | 39/39 caught, of the defects that could be graded | 37/37 caught, of the defects that could be graded | 29% less (13 matched runs) |
| Fable 5.1 | review, planted defects | 15 | 42/42 caught | 42/42 caught | 34% less |
| Opus 5.6 | two multi-file coding tasks | 40 | 40 passed | 40 passed | 44% less (with a 3-run control task) |
| Opus 5.5 | two multi-file coding tasks | 40 | 23 passed | 24 passed | 52% less (with a control task) |
| Haiku 5.5 | five multi-file coding tasks | 100 | 43 passed | 52 passed (p = 0.26) | 41% less |
| Sonnet 5.6 | the same five tasks | 100 | 78 passed | 75 passed (p = 0.74) | 47% less |
| Sonnet 5.5 | the same five tasks | 100 | 63 passed | 74 passed (p = 0.13) | 64% less |

What this supports:

- **Every model runs the FreeHand setup by default.** No significant quality difference was detected in the pooled
  runs, and fhc cost less in every row.
- **Sonnet was switched to it on 2026-12-22**, by a rule fixed before the Sonnet 5.6 runs. No task was worse under fhc
  at p < 0.01, and the task that had set the old default (Sonnet 5.5: 3 of 20 under fhc, 14 of 20 under stock,
  p = 0.001) passed 20 of 20 in both setups. `FHC_STOCK_MODELS=sonnet` restores the old default.
- **On Claude Code before 2.1.354 the alias `sonnet` runs Sonnet 5.5**, the model with that one-task gap. There, use
  the full id `claude-sonnet-5-6` or set `FHC_STOCK_MODELS=sonnet`.
- **Not measured:** interactive sessions. The review rows are all Fable.

Read the table with these limits:

- "No difference detected" is not "equal". With 13 to 100 runs per setup, a gap of a few bugs or tasks can go unseen.
- The pooled Haiku and Sonnet rows mix tasks of very different difficulty; the p-values (Fisher exact, two-sided) are
  descriptive. One Sonnet stock cell is corrected from 18 to 20 of 20: an audit found stale bytecode in the grading.
  In two of the five tasks (one of them written later) the audit also found the deciding check ambiguous.
- On Opus 5.6 everything passed in both setups, so those tasks cannot show a small quality gap.
- One of the five Sonnet 5.6 tasks failed all 40 runs, 20 in each setup, on a check already called ambiguous above. It
  says nothing about which setup is better.
- The 5.6 runs used a newer Claude Code than the 5.5 runs (2.1.354 against 2.1.310), so 5.5 against 5.6 is
  not a controlled comparison.
- The planted-defect reviews used commits in a private Python codebase, in rounds of 5, 4 and 5 planted defects, 3 runs
  each: 9 runs and 42 defects per setup. The other 6 of the 15 runs reviewed control commits with nothing planted. A defect
  counts as caught only if the review names the file or function and the actual fault. On Fable 5.2 two stock runs hit
  the time limit and left no result (one with 5 planted defects, one control), and one fhc review was only a closing
  note, in which 1 of its 4 defects could be graded. Every defect that could be graded was caught, so those rows compare
  cost, not quality.

#### The harder Fable 5.2 review test (2026-12-21)

Earlier tests hit their ceiling, so this one used 20 commits from a private web application that each introduced a bug
somebody fixed later, plus 4 commits with no known defect. The later fix was the answer key. Each setup reviewed each
commit once, with the same prompt and sandbox, no network, and a repository holding only that commit and its parent.

| | fhc | stock |
|---|---|---|
| Known bug found / partly / missed | 16 / 3 / 1 | 16 / 3 / 1 |
| Claims checked and found false | 1 of 144 | 0 of 143 |
| Distinct real defects reported | 127 | 128 |
| Cost, 24 reviews | $57.40 | $82.81 |
| Wall time, 24 reviews | 108 min | 170 min |

- fhc was cheaper in 22 of 24 pairs: 28% less per pair (95% interval 20% to 34%).
- Two graders scored the reviews without knowing the setup and agreed on all 40 grades. Separate blind checkers compared
  every other claim with the code, mostly by reading. They also marked 4 of 4 planted false claims as wrong.
- Time is approximate: fhc always went first, and other programs used the machine during some reviews.
- Each setup differed from the other on one bug each way, so this test still separates the two only weakly on quality.

## Limits and cautions

- **Terms of use:** with `--transcript` the proxy rewrites conversation messages in requests Claude Code sends
  with your sign-in. Anthropic's documents neither allow nor forbid that explicitly (checked 2026-12-08); it is a
  grey area, which is why it is off by default. An Anthropic API key (`ANTHROPIC_API_KEY`) avoids the question.
  In 5 benchmark pairs the model never edited its transcript.
- In the FreeHand setup (not models in `FHC_STOCK_MODELS`), compaction is off by default even without the proxy; on a long session add `FHC_COMPACT=1` or use handoff.
- Claude Code records the system prompt on a session's first request and reuses it on resume
  (`--system-prompt-snapshot`, on by default), so `fhc -c --done CMD` on a session started without `--done` does
  not show the finish-check paragraph; the failure message still tells the model what failed.
- The finish check and handoff are built for `-p`. Interactive: the check runs once after you exit, no resume, no
  handoff. Interactive sessions have been used less than headless `-p` runs.
- A follow-up run (resume or handoff) drops the prompt words fhc finds among your arguments. It reads flags the
  way Claude Code's parser does (`hooks/fhc_args.py` lists which flags take values, hidden ones included, as of
  2.1.170, 2.1.241 and 2.1.354); a flag missing from those lists that takes a value is read as a flag without one, so
  its value is dropped from the follow-up run.
- FreeHand setup: long output uses Claude Code's own limit. Past 40,000 characters the model sees only a short preview of the
  start (about 2,000 characters in a test run) and the path of a file with all of it; FreeHand keeps 40,000
  characters, head and tail. An earlier version rewrote commands to cut the middle, but Claude Code's permission
  check then refused every command that was not pre-allowed.
- Deny rules such as `Bash(curl:*)` are not a sandbox: Claude Code 2.1.310 ran `bash -c "curl ..."`, `eval` and
  `$(...)` forms past them; `hooks/deny_nested.py` covers some of those forms, not all (see "Nested commands and deny
  rules").
- Given up in the FreeHand setup, compared with stock Claude Code: the default prompt's guidance, the dedicated Read/Edit/Grep/Write
  tools, subagents, web tools and MCP tools.

## Provenance and licence

FreeHand: [github.com/microsoft/FreeHand](https://github.com/microsoft/FreeHand); paper:
[arXiv 2612.02442](https://arxiv.org/abs/2612.02442). `prompt.md` is adapted from FreeHand's `src/freehand/prompt.md` (commit `67dfee3`), and the meter's price table from
its `src/freehand/runtime/agent.py`. FreeHand is MIT-licensed, Copyright (c) Microsoft Corporation; its licence is
in `LICENSE-freehand`. Several features (the skills list, `--deadline`, the shared sub-session budget, background-job notices and `fhc --wait`, `fhc mcp`) follow ideas from claude-freehand ([github.com/vladsh18/claude-freehand](https://github.com/vladsh18/claude-freehand)) and were written here; `servers()` in `tools/fhc-mcp` follows the server-approval rules of its `share/mcp.py` (lines 117-131, commit `b3bd99c`), itself adapted from FreeHand; in `hooks/deny_nested.py`, `matches()`, `split()` and `check_words()` follow its `share/deny.py` (lines 64-76, 99-123 and 157-185). claude-freehand is MIT-licensed, Copyright (c) 2026 Vlad Shumlin; its licence is in `LICENSE-claude-freehand`. The rest is MIT, Copyright (c) 2026 Mudwood Labs (`LICENSE`).
