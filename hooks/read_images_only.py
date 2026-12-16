#!/usr/bin/env python3
"""PreToolUse hook for the Read tool: let the model look at images and nothing else.

Used by the opt-in `fhc --see` (also FHC_SEE=1; registered by hooks/fhc_settings.py):
with Read limited to images the model can inspect screenshots (e.g. from fhc-prove)
without Read becoming a second way to read source files.

A path is allowed only if BOTH its extension is png/jpg/jpeg/gif/webp AND the file's
first bytes are that image format's signature. Everything else (text, PDF, notebooks,
directories, missing files, symlinks to non-images, a .png that is really text) is
denied with a reason.

The hook can only deny. On allow it prints nothing and exits 0, so Claude Code's
normal permission flow decides; it never returns "allow", never rewrites the tool
input. Input it cannot parse or does not expect (not a JSON object, a tool_name that
is not a string, a relative file_path without an absolute string cwd, any error while
checking) is denied with exit code 2 (blocking error): it never fails open.

Register (settings JSON):
  {"hooks": {"PreToolUse": [{"matcher": "Read",
     "hooks": [{"type": "command", "command": "python3 /ABS/PATH/hooks/read_images_only.py"}]}]}}
"""
import json
import os
import sys

SIGNATURES = {
    "png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "jpeg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "gif": lambda b: b.startswith(b"GIF87a") or b.startswith(b"GIF89a"),
    "webp": lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP",
}
EXT_KIND = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".gif": "gif", ".webp": "webp"}


def deny(reason):
    json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                      "permissionDecision": "deny",
                                      "permissionDecisionReason": reason}}, sys.stdout)
    sys.stdout.write("\n")
    return 0


def check(path):
    """None if the path is an image we allow, else the reason to deny."""
    if not isinstance(path, str) or not path:
        return "Read is limited to images here, and no file_path was given."
    kind = EXT_KIND.get(os.path.splitext(path)[1].lower())
    if kind is None:
        return ("Read is limited to images (png, jpg, jpeg, gif, webp) in this session; %s is not one. "
                "Use Bash to read text files." % path)
    real = os.path.realpath(path)
    if not os.path.isfile(real):
        return "Read is limited to images; %s is not an existing regular file." % path
    try:
        with open(real, "rb") as f:
            head = f.read(16)
    except OSError as e:
        return "Read is limited to images; %s could not be checked (%s)." % (path, e.strerror)
    if not SIGNATURES[kind](head):
        return ("Read is limited to images; %s has an image extension but its contents are not %s."
                % (path, kind.upper()))
    return None


class BadInput(Exception):
    pass


def decide(data):
    """Exit code for one parsed hook input; prints the deny decision when there is one."""
    if not isinstance(data, dict):
        raise BadInput("not a JSON object")
    tool = data.get("tool_name")
    if not isinstance(tool, str):
        raise BadInput("tool_name is not a string")
    if tool != "Read":
        return 0          # not ours: say nothing
    ti = data.get("tool_input")
    path = ti.get("file_path") if isinstance(ti, dict) else None
    if isinstance(path, str) and path and not os.path.isabs(path):
        cwd = data.get("cwd")
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            raise BadInput("relative file_path and no absolute cwd")
        path = os.path.join(cwd, path)
    reason = check(path)
    if reason:
        return deny(reason)
    return 0


def main():
    try:
        return decide(json.loads(sys.stdin.read()))
    except BadInput as e:
        print("read_images_only: unexpected hook input (%s); blocking" % e, file=sys.stderr)
    except ValueError as e:
        print("read_images_only: cannot parse hook input (%s); blocking" % e, file=sys.stderr)
    except Exception as e:  # noqa: BLE001 - any failure denies, never allows
        print("read_images_only: error while checking (%s: %s); blocking" % (type(e).__name__, e), file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        code = main()
    except BaseException:   # even a failure outside main() must not exit 0 or 1
        code = 2
    sys.exit(code)
