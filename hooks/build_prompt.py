#!/usr/bin/env python3
"""Build fhc's system prompt: prompt.md, then the project instructions, then the finish check.

prompt.md has two slots. {transcript_section} becomes prompt-transcript.md (same folder) with the transcript path
filled in when the proxy's editable transcript is on, and is dropped otherwise. {meter_when} says when the
[harness] line comes: after each turn with the proxy, after each tool call with the hook meter (hooks/meter.py).
JOBS (background jobs: `fhc job start`, `fhc --wait`; hooks/jobs.py) follows prompt.md (and SEE) when FHC_JOBS=1,
the same in every such run so it stays in the cached prefix. With --delegate the sub-session paragraph (prompt-delegate.md, with fhc-sub's time limit from FHC_SUB_TIMEOUT)
follows prompt.md. A handoff paragraph (headless runs) and then the skills list (skills_section; FHC_SKILLS=0
leaves it out; Claude Code lists skills only through its Skill tool, which --tools Bash does not load) come before
the project instructions (then MCP, the `fhc mcp` sentence, when a server is configured); the --done paragraph, which changes from run to run, and then the deadline sentence
(--deadline; only when the run has one) come last so the rest of the prompt stays a stable cacheable prefix.

Under --system-prompt Claude Code still loads the user's memory files (~/.claude/CLAUDE.md and auto-memory) and
the project's CLAUDE.md files: measured 2026-12-10 on Claude Code 2.1.310, a -p request with --system-prompt carried
CLAUDE.md, .claude/CLAUDE.md and CLAUDE.local.md from the working directory and CLAUDE.md from a parent directory,
but not AGENTS.md. (An earlier note here, from a 2026-12-09 token count, said the project's CLAUDE.md was not loaded;
adding it here then sent it twice.) So only the file Claude Code leaves out is added, the way FreeHand adds project
files (docs/usage.md): each directory's AGENTS.md, from the filesystem root down to the working directory.
With --stock (a model in FHC_STOCK_MODELS, hooks/stock_models.py) it prints only the handoff and finish-check
paragraphs, which fhc passes with --append-system-prompt to stock Claude Code; empty output = nothing to append.
With --see (fhc --see: Read limited to images by hooks/read_images_only.py) SEE goes right after prompt.md's
"Tool: Bash." paragraph, which would otherwise say there are no other tools; without --see the prompt is unchanged.
Usage: build_prompt.py PROMPT_MD [TRANSCRIPT_PATH] [--see] [--delegate] [--handoff] [--done CMD] [--headless] [--deadline]
       build_prompt.py --stock [--handoff] [--done CMD] [--headless]
  TRANSCRIPT_PATH  include the editable-transcript paragraph (proxy on); omitted = hook meter, no transcript
  --see            include SEE after the "Tool: Bash." paragraph
  --delegate       include the sub-session paragraph (fhc-sub)
  --handoff        include the handoff paragraph ($FHC_HANDOFF)
  --done CMD       include the finish-check paragraph; with --headless it says a failure resumes the session
  --deadline       add DEADLINE (the run has a deadline, fhc --deadline / --max-minutes); ignored with --stock,
                   which has no meter
"""
import argparse
import os
import sys

HANDOFF = ("To continue in a fresh context, write a self-contained note to the file named by the environment "
           "variable FHC_HANDOFF and end your turn. The framework then starts a new session whose only message is "
           "that note. Nothing else carries over, so put in the note what the next session needs: the task, what "
           "is done, what is left, and where things are.")

DEADLINE = ("This session has a deadline. The [harness] line shows how many minutes are left; the deadline is "
            "not enforced.")


SEE = ("One exception: the Read tool is available for image files only (png, jpg, gif, webp), so you can look at "
       "screenshots and other images. Read refuses any other file; everything else goes through Bash.")
# Always in the FreeHand setup (stable, so it stays in the cached prefix; whether the model will use jobs is not
# known when the prompt is built). hooks/jobs.py does the work.
JOBS = ("Background jobs: start a long-running command with `fhc job start -- CMD` (one CMD argument runs with "
        "bash -c; the output goes to a log file it names) instead of `CMD &`. The [harness] line then shows "
        "\"running: N\" and, once, \"ended: NAME exit CODE (TIME)\" when it finishes. To wait for a job or a "
        "sub-session, run `fhc --wait [seconds]` (default 100, at most 600) instead of a sleep loop: it returns as "
        "soon as one ends. Commands started any other way are not tracked.")
# One fixed sentence (no server names, so it is the same in every run on a machine with servers), only when at least
# one MCP server is configured for the folder (tools/fhc-mcp decides, from the places Claude Code reads), the MCP
# tools are not loaded (FHC_MCP=1 loads them) and FHC_MCP_PROMPT=1 (opt-in, as JOBS: not A/B tested).
MCP = ("MCP servers are configured here but their tools are not loaded: run `fhc mcp list` to see the servers, "
       "`fhc mcp list SERVER` for a server's tools and arguments, and `fhc mcp call SERVER TOOL '{json args}'` to "
       "call one.")
TOOL_PARAGRAPH = "Tool: Bash."   # the start of the prompt.md paragraph SEE follows


def add_see(prompt):
    """prompt with SEE as its own paragraph after the one starting TOOL_PARAGRAPH; an error if there is none."""
    start = prompt.find("\n\n" + TOOL_PARAGRAPH)
    if start < 0:
        raise SystemExit(f"build_prompt.py: --see needs a paragraph starting {TOOL_PARAGRAPH!r} in the prompt")
    end = prompt.find("\n\n", start + 2)
    if end < 0:
        end = len(prompt)
    return prompt[:end] + "\n\n" + SEE + prompt[end:]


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


# A description longer than this is cut. The list sits in every request's prompt, and a skill's description is
# only there to say when to open the file; 300 characters is enough for that (a couple of sentences) and keeps a
# user with many skills from adding thousands of tokens to each request.
SKILL_DESC_MAX = 300


def frontmatter(text):
    """name and description from a leading --- block: single-line values (quotes stripped) and folded or literal
    block values (> or |, joined into one line here either way). No PyYAML: only these two keys are read."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out = {}
    i = 1
    while i < len(lines):
        line = lines[i]
        if line.strip() == "---":
            return out
        i += 1
        if not line or line[0] in " \t#" or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if value[:1] in (">", "|") and value[1:].strip("+-0123456789") == "":
            block = []
            while i < len(lines) and (not lines[i].strip() or lines[i][0] in " \t"):
                block.append(lines[i].strip())
                i += 1
            value = " ".join(b for b in block if b)
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key in ("name", "description"):
            out[key] = value
    return {}  # no closing ---: not frontmatter


def skill_dirs(cwd):
    """Skill folders, user's first, then the project's from the git root down to cwd, so a later (project) entry
    wins a name clash. The project walk stops at the git root instead of going to / as the AGENTS.md walk does:
    above a repository usually lies the user's home, whose .claude/skills (the default user folder) would then be
    read a second time as a project folder and outrank a CLAUDE_CONFIG_DIR folder. Outside a git repository only
    cwd's .claude/skills is read."""
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    dirs = [os.path.join(config, "skills")]
    chain = [cwd]
    d = cwd
    while not os.path.exists(os.path.join(d, ".git")):
        parent = os.path.dirname(d)
        if parent == d:
            chain = [cwd]  # no repository: cwd only
            break
        d = parent
        chain.append(d)
    dirs += [os.path.join(x, ".claude", "skills") for x in reversed(chain)]
    return dirs


def skills_section(cwd):
    found = {}
    for base in skill_dirs(cwd):
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for folder in names:
            path = os.path.join(base, folder, "SKILL.md")  # isfile follows a symlinked skill folder
            if not os.path.isfile(path):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    meta = frontmatter(f.read())
            except (OSError, UnicodeDecodeError):
                continue
            name = " ".join((meta.get("name") or folder).split())
            desc = " ".join((meta.get("description") or "").split())
            if len(desc) > SKILL_DESC_MAX:
                desc = desc[:SKILL_DESC_MAX - 3].rstrip() + "..."
            found[name] = (desc, os.path.abspath(path))
    if not found:
        return ""
    lines = []
    for name in sorted(found):
        desc, path = found[name]
        lines.append(f"- {name}: {desc} ({path})" if desc else f"- {name} ({path})")
    return ("# Skills\n\nThese skill files hold instructions for particular kinds of task. When your task matches a "
            "description, read that SKILL.md with Bash (cat) before starting.\n\n" + "\n".join(lines))


def mcp_configured(cwd):
    """True when tools/fhc-mcp finds at least one MCP server for cwd; False on any error (no sentence)."""
    if os.environ.get("FHC_MCP") == "1" or os.environ.get("FHC_MCP_PROMPT") != "1":
        return False
    try:
        import importlib.machinery
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "fhc-mcp")
        loader = importlib.machinery.SourceFileLoader("fhc_mcp", path)
        spec = importlib.util.spec_from_loader("fhc_mcp", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return any(not s.get("unapproved") for s, _ in mod.servers(cwd).values())
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("prompt_md", nargs="?")
    ap.add_argument("transcript", nargs="?")
    ap.add_argument("--delegate", action="store_true")
    ap.add_argument("--see", action="store_true")
    ap.add_argument("--handoff", action="store_true")
    ap.add_argument("--done")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--stock", action="store_true")
    ap.add_argument("--deadline", action="store_true")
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
    if a.see:
        prompt = add_see(prompt)
    # Opt-in (FHC_JOBS=1): one added prompt sentence moved Haiku's pass rate on a bench task (bench6, 2026-12-16:
    # bigrepo 13/20 -> 4/20), so a paragraph in every run's prompt needs its own A/B first. The commands work either way.
    if os.environ.get("FHC_JOBS") == "1":
        prompt += "\n\n" + JOBS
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
    cwd = os.path.realpath(os.getcwd())
    # Claude Code lists skills only through its Skill tool, which --tools Bash leaves out; --stock returned above.
    if os.environ.get("FHC_SKILLS", "1") != "0":
        skills = skills_section(cwd)
        if skills:
            prompt += "\n\n" + skills
    if mcp_configured(cwd):
        prompt += "\n\n" + MCP
    # Every directory from the filesystem root down to the working directory (so an AGENTS.md above the
    # repository, such as a sandbox's, is kept).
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
    if a.deadline:   # last: runs with and without a deadline share the prefix above
        prompt += "\n\n" + DEADLINE
    print(prompt)


if __name__ == "__main__":
    main()
