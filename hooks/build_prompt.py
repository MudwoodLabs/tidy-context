#!/usr/bin/env python3
"""Build fhc's system prompt: prompt.md, then the project instructions, then the finish check.

prompt.md has two slots. {transcript_section} becomes prompt-transcript.md (same folder) with the transcript path
filled in when the proxy's editable transcript is on, and is dropped otherwise. {meter_when} says when the
[harness] line comes: after each turn with the proxy, after each tool call with the hook meter (hooks/meter.py).
With --delegate the sub-session paragraph (prompt-delegate.md, with fhc-sub's time limit from FHC_SUB_TIMEOUT)
follows prompt.md. A handoff paragraph (headless runs) comes before the project instructions; the --done
paragraph, which changes from run to run, comes last so the rest of the prompt stays a stable cacheable prefix.

Under --system-prompt Claude Code still loads the user's memory files (~/.claude/CLAUDE.md and auto-memory) and
the project's CLAUDE.md files: measured 2026-12-10 on Claude Code 2.1.310, a -p request with --system-prompt carried
CLAUDE.md, .claude/CLAUDE.md and CLAUDE.local.md from the working directory and CLAUDE.md from a parent directory,
but not AGENTS.md. (An earlier note here, from a 2026-12-09 token count, said the project's CLAUDE.md was not loaded;
adding it here then sent it twice.) So only the file Claude Code leaves out is added, the way FreeHand adds project
files (docs/usage.md): each directory's AGENTS.md, from the filesystem root down to the working directory.
With --stock (a model in FHC_STOCK_MODELS, hooks/stock_models.py) it prints only the handoff and finish-check
paragraphs, which fhc passes with --append-system-prompt to stock Claude Code; empty output = nothing to append.
Usage: build_prompt.py PROMPT_MD [TRANSCRIPT_PATH] [--delegate] [--handoff] [--done CMD] [--headless]
       build_prompt.py --stock [--handoff] [--done CMD] [--headless]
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
    return [agents] if os.path.isfile(agents) else []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("prompt_md", nargs="?")
    ap.add_argument("transcript", nargs="?")
    ap.add_argument("--delegate", action="store_true")
    ap.add_argument("--handoff", action="store_true")
    ap.add_argument("--done")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--stock", action="store_true")
    a = ap.parse_args()
    if a.stock:
        parts = []
        if a.handoff:
            parts.append(HANDOFF)
        if a.done:
            parts.append("# Finish check\n\n" + done_paragraph(a.done, a.headless))
        print("\n\n".join(parts))
        return
    if not a.prompt_md:
        ap.error("PROMPT_MD is required without --stock")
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
    # Every directory from the filesystem root down to the working directory (so an AGENTS.md above the
    # repository, such as a sandbox's, is kept).
    cwd = os.path.realpath(os.getcwd())
    parts = [p for p in cwd.split(os.sep) if p]
    dirs = [os.sep] + [os.sep + os.path.join(*parts[:i]) for i in range(1, len(parts) + 1)]
    files = []
    for d in dirs:
        files += candidates(d)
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
