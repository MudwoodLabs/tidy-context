#!/usr/bin/env python3
"""Install the fhc-delegate Claude Code hooks and the fhc-audit and fhc-model-check timers from this clone.

Run by `fhc-update --links` (skipped when FHC_NO_CLAUDE_HOOKS=1). Idempotent. What it does, under $HOME:
  ~/.claude/hooks/{fhc-scope.sh, fhc-nudge-counter.sh, fhc-nudge-stop.sh, fhc-delegate-guard.sh,
                   fhc-delegate-reminder.sh}       links into this folder. A different real file already there is
                                                   moved to ~/.cache/fhc/old-hooks-TIME/, not deleted.
  ~/.local/bin/fhc-audit                           link to fhc-audit.py
  ~/.config/systemd/user/fhc-audit.{service,timer} copied (Linux only); the timer is NOT enabled (it prints how)
  ~/.config/systemd/user/fhc-model-check.{service,timer}   copied the same way (daily; tools/fhc-model-check)
  ~/.config/fhc-delegate/{guarded-repos, guarded-paths, exempt-paths}   created from the .example files only if
                                                   absent; an existing list is never changed
  ~/.claude/settings.json                          each hook is added unless some hook command there already
                                                   names its file; nothing else is changed or removed. The old
                                                   file is copied to settings.json.bak-fhc-TIME first. A
                                                   settings.json that is not a JSON object is left alone (warning).
Prints one line per action. Exit 1 only on an unexpected error.
"""
import json, os, shutil, sys, tempfile, time

HERE = os.path.dirname(os.path.realpath(__file__))
HOOKS = ["fhc-scope.sh", "fhc-nudge-counter.sh", "fhc-nudge-stop.sh", "fhc-delegate-guard.sh", "fhc-delegate-reminder.sh"]
# (event, matcher or None, file): where each hook is registered in settings.json
REGISTER = [("PostToolUse", "Bash|Read|Grep|Glob", "fhc-nudge-counter.sh"),
            ("Stop", None, "fhc-nudge-stop.sh"),
            ("PreToolUse", "Bash", "fhc-delegate-guard.sh"),
            ("SessionStart", None, "fhc-delegate-reminder.sh")]
LISTS = ["guarded-repos", "guarded-paths", "exempt-paths"]
STAMP = time.strftime("%Y%m%d-%H%M%S")


def say(msg):
    print(f"fhc-update: {msg}")


def link(src, dest, keep_dir):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.islink(dest):
        if os.path.realpath(dest) == os.path.realpath(src):
            return
        os.unlink(dest)
    elif os.path.exists(dest):
        with open(dest, "rb") as a, open(src, "rb") as b:
            same = a.read() == b.read()
        if not same:
            os.makedirs(keep_dir, exist_ok=True)
            shutil.move(dest, os.path.join(keep_dir, os.path.basename(dest)))
            say(f"moved the old {dest} to {keep_dir}/")
        else:
            os.unlink(dest)
    os.symlink(src, dest)
    say(f"linked {dest}")


def copy_if_changed(src, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.isfile(dest):
        with open(dest, "rb") as a, open(src, "rb") as b:
            if a.read() == b.read():
                return False
    shutil.copyfile(src, dest)
    say(f"installed {dest}")
    return True


def register(settings_path, hooks_dir):
    real = os.path.realpath(settings_path)   # settings.json may be a link into a dotfiles repo: write the target
    data = {}
    if os.path.exists(real):
        try:
            with open(real, encoding="utf-8") as f:
                data = json.load(f)
        except ValueError as e:
            say(f"WARNING: {settings_path} is not valid JSON ({e}); hooks not registered")
            return
        if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
            say(f"WARNING: {settings_path} has an unexpected shape; hooks not registered")
            return
    hooks = data.setdefault("hooks", {})
    present = json.dumps(hooks)
    added = []
    for event, matcher, name in REGISTER:
        if name in present:
            continue
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            say(f"WARNING: hooks.{event} in {settings_path} is not a list; {name} not registered")
            continue
        group = {"hooks": [{"type": "command", "command": os.path.join(hooks_dir, name), "timeout": 10}]}
        if matcher:
            group = {"matcher": matcher, **group}
        groups.append(group)
        added.append(f"{event}:{name}")
    if not added:
        return
    if os.path.exists(real):
        bak = f"{real}.bak-fhc-{STAMP}"
        shutil.copy2(real, bak)
        say(f"backed up {settings_path} to {bak}")
    os.makedirs(os.path.dirname(real), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(real), prefix=".settings.", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    if os.path.exists(real):
        shutil.copymode(real, tmp)
    os.replace(tmp, real)
    say(f"registered in {settings_path}: {', '.join(added)}")


def main():
    home = os.path.expanduser("~")
    claude = os.path.join(home, ".claude")
    hooks_dir = os.path.join(claude, "hooks")
    keep = os.path.join(home, ".cache", "fhc", f"old-hooks-{STAMP}")
    for h in HOOKS:
        link(os.path.join(HERE, h), os.path.join(hooks_dir, h), keep)
    link(os.path.join(HERE, "fhc-audit.py"), os.path.join(os.environ.get("FHC_BIN_DIR", os.path.join(home, ".local", "bin")), "fhc-audit"), keep)
    cfg = os.path.join(home, ".config", "fhc-delegate")
    for name in LISTS:
        dest = os.path.join(cfg, name)
        if not os.path.exists(dest):
            os.makedirs(cfg, exist_ok=True)
            shutil.copyfile(os.path.join(HERE, name + ".example"), dest)
            say(f"created {dest} from the example (edit it to change the hooks' scope)")
    if sys.platform.startswith("linux"):
        units = os.path.join(home, ".config", "systemd", "user")
        for unit, what in (("fhc-audit", "weekly audit"), ("fhc-model-check", "daily model check")):
            changed = [copy_if_changed(os.path.join(HERE, unit + ext), os.path.join(units, unit + ext))
                       for ext in (".service", ".timer")]
            if any(changed):
                say(f"{what} timer installed; if it is not enabled yet, enable it with: "
                    f"systemctl --user daemon-reload && systemctl --user enable --now {unit}.timer")
    register(os.path.join(claude, "settings.json"), hooks_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
