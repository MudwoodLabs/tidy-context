#!/usr/bin/env python3
"""Build the one settings file fhc passes to claude, and the delegate file for --delegate.

Claude Code keeps only the last --settings on its command line, so a user's own --settings after fhc's would drop
fhc's hooks (session id, meter, opt-in undo snapshots) and bashOutputMaxChars without a word. fhc therefore takes
every user --settings out of the arguments (hooks/fhc_args.py) and merges with its own:

- of the user's --settings, only the LAST counts, whole, as in Claude Code; earlier ones are not even read
  (combining them could widen permissions).
- then fhc's: the user's keys win (bashOutputMaxChars, statusLine, ...: the user's value if set), except "hooks",
  where fhc's hooks are appended to the user's for each event and never dropped. Permission rules come only from
  the user, so they reach claude unchanged.

A --settings value whose first non-blank character is "{" is inline JSON; anything else is a file path (relative to
the starting directory). A missing file, bad JSON or a value that is not a JSON object stops fhc (exit 2).

With --delegate it also writes, readable by the owner only (0400):
  RUN_DIR/user-settings.json  the merged user settings, without fhc's part (the sub's fhc adds its own); passed to
                              the sub as `--settings FILE`, so the sub has exactly the parent's settings
  RUN_DIR/delegate.json       {"token", "depth", "permissions", "dir", "upstream", "run_dir"}: what tools/fhc-sub
                              reads; fhc exports only its path and the token (FHC_DELEGATE_FILE, FHC_DELEGATE_TOKEN)
and refuses to start (exit 2) when the parent's Bash is restricted (see bash_restriction), unless
FHC_DELEGATE_ANYWAY=1: fhc-sub is no security boundary, and within one user account a model that may run fhc-sub
can, with enough effort, give a sub-session anything the account allows.

With --see (fhc --see) fhc's part also has a PreToolUse hook on Read, hooks/read_images_only.py, with
"onFailure": "block" (a hook that cannot start, crashes or times out blocks the Read instead of letting it through;
Claude Code 2.1.295 or later). That hook is the only thing keeping Read to images, so --see refuses to start (exit 2)
when Claude Code would not run it: disableAllHooks set (to anything but false) in your --settings or in any settings
file Claude Code reads (managed, local, project, user, as --setting-sources allows; any one is enough, whatever the
precedence), or allowManagedHooksOnly in managed settings (which blocks hooks from --settings). Another PreToolUse
hook that returns "allow" does not override it: Claude Code's hook docs give deny > defer > ask > allow.

When any Bash deny rule is in force at launch (--disallowedTools, your --settings, or a settings file Claude Code
reads), fhc's part also has a PreToolUse hook on Bash, hooks/deny_nested.py, with "onFailure": "block", which applies
those rules to commands nested in bash/sh -c, eval, env and command lists. The rules go to bash-deny.json next to
--out. On by default (it only denies, and only where your own rules say so); FHC_DENY_NESTED=0 turns it off.

Usage: fhc_settings.py --here DIR --out FILE --output-max N --sid-file FILE --proxy-meter 0|1 --start-dir DIR
                       --user-settings JSON_LIST [--stock] [--see] [--inherit JSON_LIST]
                       [--delegate --run-dir DIR --upstream URL|-|""]
--stock (a model in FHC_STOCK_MODELS): fhc's part has no meter hook and no bashOutputMaxChars.
Prints, NUL-separated: the effective bashOutputMaxChars ("" = none, stock only), the delegate file ("" = none), the token ("" = none).
"""
import argparse
import json
import os
import re
import secrets
import sys


class SettingsError(Exception):
    pass


def load(value, start_dir):
    """One --settings value -> dict."""
    if value.lstrip().startswith("{"):
        where, text = "inline --settings JSON", value
    else:
        path = value if os.path.isabs(value) else os.path.join(start_dir, value)
        where = f"--settings file {value!r}"
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            raise SettingsError(f"cannot read {where}: {e.strerror}")
    try:
        data = json.loads(text)
    except ValueError as e:
        raise SettingsError(f"{where} is not valid JSON: {e}")
    if not isinstance(data, dict):
        raise SettingsError(f"{where} is not a JSON object")
    for key in ("hooks", "permissions", "env"):
        if key in data and not isinstance(data[key], dict):
            raise SettingsError(f"{where}: {key!r} must be an object")
    for event, groups in (data.get("hooks") or {}).items():
        if not isinstance(groups, list):
            raise SettingsError(f"{where}: hooks.{event} must be a list")
    return data


def merge_hooks(first, second):
    out = {e: list(g) for e, g in (first or {}).items()}
    for e, g in (second or {}).items():
        out[e] = out.get(e, []) + list(g)
    return out


def merge_dict(first, second):
    out = dict(first)
    for k, v in second.items():
        if isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = out[k] + [x for x in v if x not in out[k]]
        else:
            out[k] = v
    return out


def merge_user(items):
    """The user's settings as Claude Code itself would use them: --settings takes one value, so the LAST one given
    wins whole. Earlier ones are ignored, exactly as claude ignores them (combining them could widen permissions)."""
    return dict(items[-1]) if items else {}


def merge_with_fhc(user, fhc):
    """fhc's settings under the user's: user keys win, fhc's hooks are appended per event."""
    out = dict(fhc)
    for k, v in user.items():
        if k != "hooks":
            out[k] = v
    out["hooks"] = merge_hooks(user.get("hooks"), fhc.get("hooks"))
    return out


def fhc_own(here, limit, sid_file, proxy_meter, stock=False, see=False, deny_file=None):
    """fhc's own settings. stock (a model in FHC_STOCK_MODELS): no meter hook and no bashOutputMaxChars.
    see (fhc --see): the PreToolUse hook that limits Read to images. deny_file (a JSON list of Bash deny rules):
    the PreToolUse hook on Bash that applies them to nested commands (hooks/deny_nested.py)."""
    def cmd(rel, *args):
        return " ".join(["python3", json.dumps(here + "/" + rel)] + [json.dumps(a) for a in args])
    hooks = {"SessionStart": [{"hooks": [{"type": "command", "command": cmd("hooks/session_start.py", sid_file),
                                          "timeout": 10}]}]}
    if not proxy_meter and not stock:  # the proxy writes its own meter line; one meter only
        hooks["PostToolUse"] = [{"matcher": "*", "hooks": [{"type": "command", "command": cmd("hooks/meter.py"),
                                                           "timeout": 10}]}]
    # Undo snapshots at the start and end of each turn (hooks/snapshot.py): opt-in with FHC_SNAPSHOT=1 while
    # fhc-undo's restore is being redesigned (docs/undo-and-history.md, "Status").
    if os.environ.get("FHC_SNAPSHOT", "0").lower() in ("1", "true", "yes", "on"):
        snap = [{"hooks": [{"type": "command", "command": cmd("hooks/snapshot.py"), "timeout": 60}]}]
        hooks["UserPromptSubmit"] = snap
        hooks["Stop"] = snap
    if see:
        hooks["PreToolUse"] = [{"matcher": "Read", "hooks": [{"type": "command",
                                                             "command": cmd("hooks/read_images_only.py"),
                                                             "timeout": 10, "onFailure": "block"}]}]
    if deny_file:
        hooks.setdefault("PreToolUse", []).append(
            {"matcher": "Bash", "hooks": [{"type": "command", "command": cmd("hooks/deny_nested.py", deny_file),
                                           "timeout": 10, "onFailure": "block"}]})
    own = {"statusLine": {"type": "command", "command": cmd("statusline/statusline.py")}, "hooks": hooks}
    if not stock:
        own["bashOutputMaxChars"] = limit
    return own


# ---------------------------------------------------------------- --delegate: is the parent's Bash restricted?

PLAIN_BASH = {"Bash", "Bash(*)"}
OPEN_MODES = {"bypassPermissions", "auto"}


def rules(values):
    """Split --allowedTools values ("Bash Read", "Bash(git *),Edit") into rules; spaces inside (...) are kept."""
    out = []
    for v in values:
        cur, depth = "", 0
        for ch in v:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            if depth == 0 and (ch == "," or ch.isspace()):
                if cur:
                    out.append(cur)
                cur = ""
            else:
                cur += ch
        if cur:
            out.append(cur)
    return out


def flag_values(args, names):
    """Values of the named flags in an inherit list (VALUE or VARIADIC style, or --flag=value)."""
    out, i = [], 0
    while i < len(args):
        name, eq, val = args[i].partition("=")
        i += 1
        if name not in names:
            continue
        if eq:
            out.append(val)
            continue
        while i < len(args) and not args[i].startswith("-"):
            out.append(args[i])
            i += 1
            if name in ("--permission-mode", "--setting-sources"):
                break
    return out


MANAGED = ["/etc/claude-code/managed-settings.json", "/Library/Application Support/ClaudeCode/managed-settings.json"]


def file_settings(inherit, start_dir, config_dir, managed=None):
    """Settings files Claude Code would read besides --settings, highest precedence first: managed, local,
    project, user (as --setting-sources allows). managed: the managed settings paths (default MANAGED; tests pass
    their own)."""
    src = flag_values(inherit, {"--setting-sources"})
    sources = set(re.split(r"[,\s]+", src[-1].strip())) if src else {"user", "project", "local"}
    paths = list(MANAGED if managed is None else managed)
    if "--restricted" not in inherit:
        if "local" in sources:
            paths.append(os.path.join(start_dir, ".claude", "settings.local.json"))
        if "project" in sources:
            paths.append(os.path.join(start_dir, ".claude", "settings.json"))
        if "user" in sources:
            paths.append(os.path.join(config_dir, "settings.json"))
    out = []
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            out.append((p, d))
    return out


def bash_restriction(inherit, user, start_dir, config_dir):
    """None if the parent session may run any Bash command, else why not. Restricted: plan mode; bypassPermissions or
    --dangerously-skip-permissions (fhc-sub never runs under them); any Bash deny or ask rule, plain or patterned;
    Bash allow rules that are all patterned (Bash(...)); or a mode that asks for Bash (default, manual, acceptEdits,
    dontAsk, or none named) without a plain `Bash` allow rule. Reads the permission flags, your last --settings and
    Claude Code's settings files; a rule added during an interactive session is not seen."""
    files = file_settings(inherit, start_dir, config_dir)
    managed = [d for p, d in files if "managed-settings" in p]
    others = [d for p, d in files if "managed-settings" not in p]
    ordered = managed + [user] + others           # precedence for defaultMode

    def perms(d):
        p = d.get("permissions")
        return p if isinstance(p, dict) else {}
    modes = flag_values(inherit, {"--permission-mode"})
    mode = modes[-1] if modes else next((perms(d)["defaultMode"] for d in ordered
                                         if isinstance(perms(d).get("defaultMode"), str)), "default")
    allow = rules(flag_values(inherit, {"--allowedTools", "--allowed-tools"}))
    deny = rules(flag_values(inherit, {"--disallowedTools", "--disallowed-tools"}))
    for d in ordered:
        allow += [r for r in perms(d).get("allow") or [] if isinstance(r, str)]
        deny += [r for r in perms(d).get("deny") or [] if isinstance(r, str)]
    if any(a.partition("=")[0] == "--dangerously-skip-permissions" for a in inherit):
        return "the session skips permission checks (--dangerously-skip-permissions; fhc-sub never runs under it)"
    if mode == "bypassPermissions":
        return "the session runs in bypassPermissions mode (fhc-sub never runs under it)"
    if mode == "plan":
        return "the session runs in plan mode"
    if any(r in PLAIN_BASH for r in deny):
        return "Bash is denied"
    if any(r.startswith("Bash(") for r in deny):
        return "some Bash commands are denied (%s)" % ", ".join(r for r in deny if r.startswith("Bash("))
    asks = []
    for d in ordered:
        asks += [r for r in perms(d).get("ask") or [] if isinstance(r, str)]
    if any(r == "Bash" or r.startswith("Bash(") for r in asks):
        return "some Bash commands need approval (ask rules)"
    plain = any(r in PLAIN_BASH for r in allow)
    patterned = [r for r in allow if r.startswith("Bash(") and r not in PLAIN_BASH]
    if patterned and not plain:
        return "Bash is allowed only for some commands (%s)" % ", ".join(patterned)
    if mode not in OPEN_MODES and not plain:
        return "the permission mode is %s and Bash is not allowed as a whole (no plain `Bash` allow rule)" % mode
    return None


def bash_deny_rules(inherit, user, start_dir, config_dir):
    """Every Bash deny rule in force at launch: --disallowedTools, your --settings and the settings files Claude Code
    reads (as --setting-sources allows). For hooks/deny_nested.py; a rule added to a file later is not seen."""
    found = rules(flag_values(inherit, {"--disallowedTools", "--disallowed-tools"}))
    for d in [user] + [d for _, d in file_settings(inherit, start_dir, config_dir)]:
        p = d.get("permissions")
        found += (p.get("deny") or []) if isinstance(p, dict) else []
    out = []
    for r in found:
        if isinstance(r, str) and re.fullmatch(r"\s*Bash(\(.*\))?\s*", r, re.S) and r.strip() not in out:
            out.append(r.strip())
    return out


def see_refusal(inherit, user, start_dir, config_dir):
    """None if Claude Code will run fhc's hooks, else why not (for --see, whose Read hook must run)."""
    sources = [("your --settings", user)] + file_settings(inherit, start_dir, config_dir)
    for where, d in sources:
        if d.get("disableAllHooks") not in (None, False):
            return f"disableAllHooks is set in {where}"
    for where, d in sources:
        if "managed-settings" in where and d.get("allowManagedHooksOnly") not in (None, False):
            return f"allowManagedHooksOnly is set in {where}, which blocks fhc's hooks"
    return None


DELEGATE_EXPLAIN = ("Allowing the model to run fhc-sub is equivalent to allowing it to run claude: a determined "
                    "model can give a sub-session any permissions your account allows. Use --delegate only when "
                    "the session may already run arbitrary commands (e.g. --allowedTools Bash, or auto mode). "
                    "Set FHC_DELEGATE_ANYWAY=1 to start anyway.")


def write_private(path, data):
    """Create path with mode 0400 (fails if it exists) and write data as JSON."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--here", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--output-max", type=int, required=True)
    ap.add_argument("--sid-file", required=True)
    ap.add_argument("--proxy-meter", default="0")
    ap.add_argument("--start-dir", required=True)
    ap.add_argument("--user-settings", default="[]")
    ap.add_argument("--delegate", action="store_true")
    ap.add_argument("--stock", action="store_true")
    ap.add_argument("--see", action="store_true")
    ap.add_argument("--inherit", default="[]")
    ap.add_argument("--run-dir", default="")
    ap.add_argument("--upstream", default="")
    a = ap.parse_args(argv)
    try:
        given = json.loads(a.user_settings)
        user = merge_user([load(given[-1], a.start_dir)] if given else [])
        if user.get("disableAllHooks") is True:
            print("fhc: your --settings sets disableAllHooks, which also turns off fhc's own hooks: no meter line, "
                  "no session-id record, and no undo snapshots even with FHC_SNAPSHOT=1.", file=sys.stderr)
        config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
        if a.see:
            why = see_refusal(json.loads(a.inherit), user, a.start_dir, config_dir)
            if why:
                raise SettingsError(f"--see refused: {why}. With hooks off, Read would not be limited to images. "
                                    "Turn hooks on or run without --see.")
        deny_file = None
        if os.environ.get("FHC_DENY_NESTED", "1").lower() not in ("0", "false", "no", "off"):
            bash_deny = bash_deny_rules(json.loads(a.inherit), user, a.start_dir, config_dir)
            if bash_deny:
                deny_file = os.path.join(os.path.dirname(os.path.abspath(a.out)), "bash-deny.json")
                with open(deny_file, "w", encoding="utf-8") as f:
                    json.dump(bash_deny, f)
        final = merge_with_fhc(user, fhc_own(a.here, a.output_max, a.sid_file, a.proxy_meter == "1", a.stock,
                                             a.see, deny_file))
        limit = final.get("bashOutputMaxChars")
        if a.stock and limit is None:
            limit = ""                         # stock Claude Code: fhc sets no output limit
        elif not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise SettingsError(f"bashOutputMaxChars must be a positive whole number, not {limit!r}")
        dfile = token = ""
        if a.delegate:
            inherit = json.loads(a.inherit)
            why = bash_restriction(inherit, user, a.start_dir, config_dir)
            if why and os.environ.get("FHC_DELEGATE_ANYWAY") != "1":
                raise SettingsError(f"--delegate refused: {why}. {DELEGATE_EXPLAIN}")
            if user:
                us = os.path.join(a.run_dir, "user-settings.json")
                write_private(us, user)
                inherit = inherit + ["--settings", us]
            token = secrets.token_hex(16)
            dfile = os.path.join(a.run_dir, "delegate.json")
            write_private(dfile, {"token": token, "depth": 0, "permissions": inherit, "dir": a.start_dir,
                                  "upstream": a.upstream or None, "run_dir": a.run_dir})
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(final, f)
    except SettingsError as e:
        print(f"fhc: {e}", file=sys.stderr)
        return 2
    sys.stdout.write("".join(x + "\0" for x in (str(limit), dfile, token)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
