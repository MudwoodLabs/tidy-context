---
name: fhc-delegate
description: Hand a well-specified, Bash-only coding or review task from a thread to fhc (headless, on a machine where fhc is installed) and keep planning, reporting and memory in the thread. Use when the work can be written as one prompt and needs only a shell.
---

# fhc-delegate

Status: written from three trials on 2026-12-10; not a tested policy, the evidence is listed at the end.

## Scope

This skill is meant to apply to every task on a machine where it is installed, including a session that another session starts there. A task that fails a check below is still not skipped silently: it ends with the `Ran on: stock (not delegable: …)` marker. "Not installed here" is not a reason to skip fhc while the user has a machine with fhc that the session can reach: a session elsewhere (a cloud container, for example) hands each qualifying task to a session on that machine. If that machine cannot be reached, it asks the user before doing the task without fhc. Only a user with no such machine gets the work done without fhc and without that question, and the report says so. If one session briefs another, the brief states this rule.

## Delegate when ALL of these hold

- The task is specified well enough to be one prompt with a stated finish line (a fix plus a test, a review verdict, a measurement).
- Bash is enough. fhc has no skills, no MCP, no web search, no subagents, and no Read/Edit tools.
- The result can be checked afterwards by running something (tests, a probe, a diff), not only by reading the report.

If only one step of a job fails a check, delegate the rest and name the step you kept.

Do not gate on task length. Short tasks lose little, long ones gain more (reasoned, not yet measured; see "Measure it").

## Keep in the delegating session

- Anything needing a decision from the user, a skill, MCP, the browser, web lookups, or a cross-project read.
- Security-review panels (`review:security-panel`) and Mythos runs. A single Opus review, re-review or change verdict is not in this list: see "Opus reviews and checks".
- The extra review of high-risk-path work (files the project's instructions say need extra review). The work itself may be delegated; a high-risk diff is not done until the delegating session has read the diff itself, had it reviewed as the repo requires (an Opus review through `fhc --model opus`, see "Opus reviews and checks", plus a Mythos pass or security panel where the repo's Tier 2 rules ask for one), and checked with `git diff --stat` that no other high-risk file changed.
- Merging, deploys, PRs, memory writes and the final report.

("The thread" below means the session that delegates and reports to the user.)

## Choose the arm (the user sets the mode)

For a task that passes the checks above, run `~/.claude/skills/fhc-delegate/arm.sh` and follow its answer. It prints `fhc` or `stock` and the mode it used. If the arm is `stock`, do the task in the thread as usual; it is still logged.

The user sets the mode, in this order of precedence:
1. `FHC_DELEGATE_MODE` in the environment (per session),
2. the first word of `~/.config/fhc-delegate/mode` (standing setting; delete the file to return to the default),
3. default `fhc`: every delegable task goes to fhc. fhc runs every model in the FreeHand setup unless `FHC_STOCK_MODELS` lists it (see the README); the marker's setup says which ran.

Modes: `fhc` (always delegate; the default), `stock` (never delegate). Tasks are never assigned at random, and any other value makes the script exit 2; do not guess, ask the user. If the user names an arm for a task in words, use it and log mode=`user`.

## Local models first (experimental, off by default)

`fhc-local` lets a local model server try a small fix before fhc. It never calls Claude. Use it only when all of these hold: the arm is `fhc`; `fhc-local --status` prints `on` (it runs the config's `gate` command, if there is one; a refusal prints `off`, and the gate is not to be worked around); and the task is a small, clear coding fix with a test that proves it. Reviews, analysis, larger or multi-part work, high-risk paths, and anything needing the network or a service the sandbox lacks go straight to fhc.

1. In a fresh linked worktree, write the failing test first where practical and commit it there. The worktree must be clean.
2. `fhc-local --check 'CMD' --protect TEST-FOLDER < task.md`. Protect the whole test folder, not only the test file: a new file beside it can shadow it. CMD must fail on the unchanged files; fhc-local runs it there itself. The model and CMD work on a private copy of the tracked files, in a sandbox without network: ignored files (a virtualenv, `node_modules`) are not there unless the config mounts them from outside the worktree. If the test guard refuses a CMD such as `cd a && pytest`, put `FHC_ARM=stock` in front of `fhc-local`; the arm is still `fhc`.
3. By exit status:
   - **0** fixed: the change is in the worktree, not staged. First read the saved `diff.patch` (the path is in the output), before running any git command there or the code: git hooks (`git commit`) and filters (even `git diff`, `git status`) run scripts of the repository outside any sandbox, and a `WARNING:` line names the delivered files it can tell they may run (it can miss some, and warn without cause). Then look at the "dropped" lines and re-run the tests yourself (step 4 of "How to run it"). In the trials the slips were at the edges: look for short or empty inputs, hidden error causes, and comments that claim more than the code does.
   - **1** not fixed; nothing was written to the worktree. Send the task to `fhc --model sonnet`, with the output in the `last check output` file it names. If it says the worktree was changed during the run, read what changed first; if it says `in the way`, an ignored file or empty folder it names blocks the fix. In both cases the diff that passed is saved.
   - **2** fix the call.
   - **3** (off, the gate refused, or busy) go straight to fhc. Do not count it as a failed try.
   - **4** the run did not finish (an internal error or a signal). Read the reason. If the output says `PARTLY WRITTEN` or has a `WARNING:` line, read the saved diff before any git command there, `git status` included; otherwise check `git status` before anything else. Do not count it as a failed try.

Marker: `Ran on: fhc-local (mode fhc) · <tier> · try 1 · $0 · 312 s` (tier, try and seconds from its output). After a fallback, the usual fhc marker with ` · after local: failed`. Log line: arm `local`, model = the tier name, cost 0, plus `local_result` (the `outcome` in result.json). No marker and no log line for a run that was off, busy or refused: nothing was delegated.

## Show which arm ran (visible in any Claude Code front end)

End the reply for every task that went through "Choose the arm" with one marker line, as plain text on its own line, so it shows in the desktop app, the terminal and the VS Code panel alike:

- Delegated: `Ran on: fhc (mode fhc) · setup freehand · sonnet · $0.30 · 54 s` (setup = what fhc really ran: `freehand`, or `stock` when fhc sent the model to stock Claude Code, read from fhc's stderr line `running stock Claude Code` or the run's `setup` file; model = the `--model` value you passed; cost and wall time from its JSON result, API-equivalent list price). Sonnet runs are `setup freehand` by default, but `FHC_STOCK_MODELS` can change that on any machine, so read the run's `setup` file rather than assume it.
- Mode says never delegate: `Ran on: stock (mode stock) · <thread model> · why: delegation off` (thread model = the model your session reports; write `model unknown` if you did not read it; add the cost only if you measured it).
- Skipped because the task failed a check above: `Ran on: stock (not delegable) · <thread model> · why: <short reason>`, a few words naming the check it failed, in the project's own terms where it has them: `needs MCP`, `needs a skill`, `needs the browser`, `needs a decision from the user`, `not checkable by running something`.

- The user named stock for this task: `Ran on: stock (mode user) · <thread model> · why: user chose`.

Every stock marker ends with `why:` (after the cost, if you write one), so a reader can tell delegation turned off apart from a task that could not be delegated. The `why:` must name the failed check. A short read or status turn needs no more than its reason, but on a turn with 8 or more hands-on calls and no fhc launch the Stop hook questions a reason in which it recognises none of the checks (it looks for known wording and lists it).

Use the mode exactly as `arm.sh` printed it, or `user` when the user named the arm. Never write a cost you did not read from a result. The marker is separate from the log line; write both.

Where only the message you post reaches the user (a chat or hosted thread), put the marker as the last line of that message, not in text outside it. Standing mode for sessions that another session opens: only the file `~/.config/fhc-delegate/mode` reaches them reliably; an environment variable set in the user's terminal may not. `~/.claude/skills/fhc-delegate/arm.sh --show` prints the current mode and where it came from.

## Routing between sessions

Sessions on a machine with fhc installed have this skill; a hosted session elsewhere does not, so it hands qualifying tasks to a session on a machine that does, and its brief says that this skill applies (see Scope). The skill lives in the tidy-context repo (`skills/fhc-delegate/`) and `~/.claude/skills/fhc-delegate` links to it, so `fhc-update` updates fhc and this skill together; never edit a machine's copy by hand. The session that starts a qualifying task does not pick the arm; the session that runs it runs `arm.sh` itself. Do not accept an arm passed in a brief unless it says the user asked for it (then mode `user`).

## How to run it

1. Fresh worktree from the repo's default branch, e.g. `origin/main` or `origin/master` (one per task). Run fhc inside it.
2. Prompt file with: the task, the finish line, "do not commit, push, deploy or touch other directories", "say plainly what you could not run; do not claim a pass you did not see", and "You are the delegated session: do this task yourself. Do not hand it to fhc, fhc-delegate or another session, and do not write a 'Ran on:' line; the session that sent this task reports the arm." The delegate loads the same CLAUDE.md files as the thread, so without that line a rule there that says to delegate work, or to end reports with the marker, applies to it too (seen 2026-12-10: a delegated run weighed delegating again and wrote its own marker, naming no arm).
   Write briefs with the Write tool, not inside a Bash command: a deny rule can match words inside the brief text.
   When the task touches high-risk paths, the brief names the high-risk files it may edit and says every other high-risk file stays untouched. In one trial (2026-12-10, one sample), stock Claude Code edited a high-risk file despite a "Do NOT edit any file listed as high-risk" line and fhc did not, so check the diff rather than trust the line.
   For a "does bug X happen" task, the claim is the delegating session's guess, so the brief must say so:
   - State it as a hypothesis ("I suspect X"), never as background fact.
   - Do not write the expected value or the assertion into the brief. Ask the worker to derive the expected value from the code's own accounting first, and to report `PREMISE: holds` or `PREMISE: fails` with the lines that show it, before writing any test.
   - If the premise fails, the finish line is that report, not a test.
   Why: on 2026-12-10 a brief told fhc which value to assert; the test failed on main and looked like a bug, but the expected value was wrong (the app never counted that player as on the field). fhc did what it was asked; the error came from the brief.
3. `fhc -p "$(cat prompt)" --model <model> --permission-mode acceptEdits --allowedTools "Bash" --output-format json`, in the background, with a Monitor on the result file. Use the cheapest model that fits, by name: `haiku` for bulk mechanical work, `sonnet` for well-specified fixes, `opus` only where judgement decides the result. The names follow new releases, a typed id does not; `fhc-model-check` keeps the installed Claude Code, which resolves them, up to date (`--status` shows what each name runs). Read `modelUsage` in the result to see what ran. A Claude Code before 2.1.354 runs `opus` and `sonnet` as 5.5: update it. Every model, Sonnet included, runs the FreeHand setup by default; `FHC_STOCK_MODELS=sonnet` runs Sonnet as stock Claude Code instead (see the README). Without `--model`, fhc decides from the model Claude Code would pick (ANTHROPIC_MODEL, then a settings `model`) and says on stderr where it came from; pass `--model` anyway so the log names it.
4. Read the diff yourself. Re-run the tests the report names. Plant a failure in the code under test and confirm the new test catches it, as the repo rules require.
   For a reproducing test (one that fails on the base), the plant runs the other way: apply the narrowest real fix and check the test passes. A change that only makes the assertion true (in that run, enlarging the field) proves nothing. Before calling it a bug, re-check the premise yourself against the code, not against the worker's report.
5. Open the PR from the delegating session, following the project's rules.

## Opus reviews and checks

A hostile review, a re-review of a fix round, a change verdict or any other Opus check of a worker's diff passes the checks above, so it goes through "Choose the arm" like any task. When the arm is `fhc`, the delegating session launches it as `fhc -p "$(cat prompt)" --model opus ...` (step 3 below; read-only: add "change nothing" to the prompt), in a fresh worktree at the commit under review. Do not launch it as an Agent-tool subagent with `model: opus`: that runs stock Claude Code with the full prompt, not fhc (seen 2026-12-15 to 12-17: every Opus verdict on one machine ran that way). Only when the arm is `stock` does it run as a subagent, and the marker says so.

- fhc has no skills: for a change verdict, paste the change-verdict skill's rubric (its SKILL.md) into the prompt, and ask for the same JSON block back.
- The prompt keeps the "You are the delegated session: do this task yourself" line. It stops the reviewer from handing the check on; it does not stop the delegating session from running the check through fhc.
- Sonnet workers and Opus checks are separate runs with separate markers and log rows: both `setup freehand` by default.

## Isolation for review-style runs

For runs that must not see other files (calibrations, blind reviews): clean `CLAUDE_CONFIG_DIR` with only the login symlink; Claude Code's Bash sandbox with `failIfUnavailable`, `allowUnsandboxedCommands: false`, a deny list for the home folder (`$HOME`), any mounted shares such as `/mnt`, and the scratch folder, and `sandbox.network.deniedDomains: ["*"]`. Only use `--permission-mode bypassPermissions` together with that sandbox, after a probe on the same flags shows: network blocked, home unreadable, case folder read-only. Bypass mode alone let the sandbox proxy open connections (measured 2026-12-10), and the auto-mode classifier will refuse a bypass run that is not set up this way or that the user has not asked for.

## Measure it (every delegation)

Append one JSON line per run to this machine's log (local, never committed), at the path `~/.claude/skills/fhc-delegate/arm.sh --log` prints. Fields: date, task, arm, mode (as printed by arm.sh, or `user`), model (the full id from `modelUsage`, so a name like `sonnet` stays comparable across releases; no notes), setup (`freehand` or `stock`: what fhc really ran, from its stderr line or the run's `setup` file; `null` for arm `stock`), fhc cost and turns from the JSON result, the thread's own cost for the same stretch (`bench/sessions.py` where that machine has it; otherwise write `null` and say it was not measured), wall time, and whether the diff was accepted as is. After about 20 delegations, compare with stock sessions of similar tasks. Until then, report only what the log shows.

## Evidence so far (list-price cost; details in the README under Measurements)

| Work | Model | Quality, fhc vs stock | fhc cost |
|---|---|---|---|
| Code review, 24 real commits | Fable 5.2 | 16 of 20 known bugs each | 31% less |
| Multi-file coding, 40 runs each | Opus 5.6 | 40 vs 40 passed; too easy to show a small gap | 44% less |
| Multi-file coding, 40 runs each | Opus 5.5 | 23 vs 24 passed | 52% less |
| Multi-file coding, 100 runs each | Haiku 5.5 | 43 vs 52 passed, not significant | 41% less |
| Multi-file coding, 100 runs each | Sonnet 5.6 | 78 vs 75 passed, not significant | 47% less |
| Multi-file coding, 100 runs each | Sonnet 5.5 | 63 vs 74 passed; most of the gap is one task | 64% less |

- So reviews and multi-file coding belong on fhc, on every model, whenever the checks above hold. (The review rows are Fable only.)
- On one Sonnet 5.6 task all 40 runs failed, on a check already found ambiguous. The 5.6 runs used a newer Claude Code than the 5.5 runs, so 5.5 against 5.6 is not a controlled comparison.
- Small single tasks (2026-12-10, one run each): a contrast fix cost $0.30 on fhc and $0.51 on stock; a fix plus test $0.545 and $0.578.
- Not measured: what delegating saves inside a long thread; the cost of the hand-off itself.
