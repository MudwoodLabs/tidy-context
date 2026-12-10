#!/usr/bin/env python3
"""Build fhc's system prompt: prompt.md, then the project instructions, then the finish check.

prompt.md has two slots. {transcript_section} becomes prompt-transcript.md (same folder) with the transcript path
filled in when the proxy's editable transcript is on, and is dropped otherwise. {meter_when} says when the
[harness] line comes: after each turn with the proxy, after each tool call with the hook meter (hooks/meter.py).
With --delegate the sub-session paragraph (prompt-delegate.md, with fhc-sub's time limit from FHC_SUB_TIMEOUT)
follows prompt.md. A handoff paragraph (headless runs) comes before the project instructions; the --done
paragraph, which changes from run to run, comes last so the rest of the prompt stays a stable cacheable prefix.

Under --system-prompt Claude Code still loads the user's memory files (~/.claude/CLAUDE.md and auto-memory:
measured 2026-12-09, a -p request with a 3-word system prompt cost 38,133 input tokens with a 23.3K-token user
CLAUDE.md present), but not the project's CLAUDE.md (measured: same token count with and without one). So only
the project files are added here, the way FreeHand adds them (docs/usage.md): from the filesystem root down to
the working directory each directory's AGENTS.md, or its CLAUDE.md / .claude/CLAUDE.md where it has none.
~/.claude/CLAUDE.md is skipped even if a directory walk reaches ~/.claude, so it is not sent twice.
Usage: build_prompt.py PROMPT_MD [TRANSCRIPT_PATH] [--delegate] [--handoff] [--done CMD] [--headless]
  TRANSCRIPT_PATH  include the editable-transcript paragraph (proxy on); omitted = hook meter, no transcript
  --delegate       include the sub-session paragraph (fhc-sub)
  --handoff        include the handoff paragraph ($FHC_HANDOFF)
  --done CMD       include the finish-check paragraph; with --headless it says a failure resumes the session
"""
import argparse
import os
import sys

HANDOFF = ("To continue in a fresh context, write a self-contained note to the file named by the environment "
           "variable FHC_HANDOFF and end your turn. The framework then starts a new session whose only message is "
           "that note. Nothing else carries over, so put in the note what the next session needs: the task, what "
           "is done, what is left, and where things are.")


def done_paragraph(cmd, headless):
    if headless:
        return ("When you end your turn, the framework runs this check in the starting directory:\n\n"
                f"    {cmd}\n\nIf it fails, you are shown its exit code and the end of its output, and the session "
                "continues so you can fix the cause.")
    return ("When this session ends, the framework runs this check in the starting directory:\n\n"
            f"    {cmd}\n\nMake sure it passes before you finish.")


def duration(seconds):
    if seconds % 60 == 0 and seconds >= 60:
        m = seconds // 60
        return f"{m} minute" + ("s" if m != 1 else "")
    return f"{seconds} seconds"


def candidates(d):
    agents = os.path.join(d, "AGENTS.md")
    if os.path.isfile(agents):
        return [agents]
    return [p for p in (os.path.join(d, "CLAUDE.md"), os.path.join(d, ".claude", "CLAUDE.md")) if os.path.isfile(p)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("prompt_md")
    ap.add_argument("transcript", nargs="?")
    ap.add_argument("--delegate", action="store_true")
    ap.add_argument("--handoff", action="store_true")
    ap.add_argument("--done")
    ap.add_argument("--headless", action="store_true")
    a = ap.parse_args()
    prompt = open(a.prompt_md, encoding="utf-8").read()
    if a.transcript:
        section = open(os.path.join(os.path.dirname(os.path.abspath(a.prompt_md)), "prompt-transcript.md"),
                       encoding="utf-8").read().strip().replace("{transcript_path}", a.transcript)
        prompt = prompt.replace("{transcript_section}", section)
        prompt = prompt.replace("{meter_when}", "After each turn")
    else:
        prompt = prompt.replace("{transcript_section}\n\n", "").replace("{transcript_section}", "")
        prompt = prompt.replace("{meter_when}", "After each tool call")
    prompt = prompt.rstrip()
    if a.delegate:
        try:
            timeout = int(os.environ.get("FHC_SUB_TIMEOUT") or 900)
        except ValueError:
            timeout = 900
        text = open(os.path.join(os.path.dirname(os.path.abspath(a.prompt_md)), "prompt-delegate.md"),
                    encoding="utf-8").read().strip()
        prompt += "\n\n" + text.replace("{timeout}", duration(timeout))
    if a.handoff:
        prompt += "\n\n" + HANDOFF
    # Every directory from the filesystem root down to the working directory, as Claude Code reads CLAUDE.md
    # from the working directory upward (so a CLAUDE.md above the repository, such as a sandbox's, is kept).
    cwd = os.path.realpath(os.getcwd())
    parts = [p for p in cwd.split(os.sep) if p]
    dirs = [os.sep] + [os.sep + os.path.join(*parts[:i]) for i in range(1, len(parts) + 1)]
    files = []
    for d in dirs:
        files += candidates(d)
    # Claude Code loads the user-level file itself (see the docstring).
    seen = {os.path.realpath(os.path.join(os.path.expanduser("~"), ".claude", "CLAUDE.md"))}
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        seen.add(os.path.realpath(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "CLAUDE.md")))
    files = [f for f in files if not (os.path.realpath(f) in seen or seen.add(os.path.realpath(f)))]
    sections = []
    for f in files:
        sections.append(f"Instructions from {f}:\n\n" + open(f, encoding="utf-8").read().strip())
    if sections:
        prompt += "\n\n# Project instructions\n\n" + "\n\n".join(sections)
    if a.done:
        prompt += "\n\n# Finish check\n\n" + done_paragraph(a.done, a.headless)
    print(prompt)


if __name__ == "__main__":
    main()
