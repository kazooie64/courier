"""Opt-in Claude Code receiver for the installed Windows Courier skill."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

EVENTS = ("PostToolUse", "Stop")


def check(ok, message):
    if not ok:
        raise ValueError(message)


def unique(items):
    obj = dict(items)
    check(len(obj) == len(items), "Duplicate JSON fields in Claude settings")
    return obj


def registration(home):
    script = home / ".claude/skills/courier/scripts/active_inbox.py"
    python = Path(sys.executable).resolve(strict=True)
    for path in (script, script.with_name("push_identity.py")):
        check(path.is_file() and path.resolve() == path and path.stat().st_nlink == 1,
              "Install the Claude skill first")
    def quote(p):
        value = p.as_posix()
        check(not any(ord(c) < 32 or c in "\u2018\u2019\u201a\u201b" for c in value),
              "Unsupported path in hook command")
        return "'" + value.replace("'", "''") + "'"
    command = f"& {quote(python)} -I -B -X utf8 {quote(script)} --hook"
    return {"hooks": [dict(type="command", shell="powershell", command=command, timeout=15)]}


def snapshot(path):
    if not os.path.lexists(path):
        return None
    check(path.is_file() and path.resolve() == path and path.stat().st_nlink == 1,
          "Refusing linked or redirected settings")
    return path.read_bytes()


def configure(home, action):
    folder = home / ".claude"
    check(folder.resolve() == folder and folder.is_dir()
          and Path(os.environ.get("CLAUDE_CONFIG_DIR", folder)).resolve() == folder,
          "Use the default Claude profile")
    path = folder / "settings.json"
    original = snapshot(path)
    settings = json.loads(original if original is not None else b"{}", object_pairs_hook=unique)
    check(isinstance(settings, dict), "Invalid Claude settings")
    if action != "remove":
        check(not settings.get("disableAllHooks"), "Claude hooks are disabled. Settings unchanged")
    group = registration(home)
    hooks = settings.setdefault("hooks", {})
    check(isinstance(hooks, dict), "Invalid Claude hooks")
    changed = False
    for event in EVENTS:
        values = hooks.setdefault(event, [])
        check(isinstance(values, list), "Invalid Claude event")
        matches = [v for v in values if "active_inbox.py" in json.dumps(v).lower()]
        check(not matches or matches == [group], "Review the existing Courier hook. Settings unchanged")
        if action == "remove" and matches:
            values.remove(group)
            if not values:
                del hooks[event]
            changed = True
        elif action == "enable" and not matches:
            values.append(group)
            changed = True
        elif action == "check":
            check(matches, "Active inbox hooks are not enabled")
    if not changed:
        return {"configured": action != "remove", "changed": False}
    data = (json.dumps(settings, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    backup = None
    if original is not None:
        with tempfile.NamedTemporaryFile(dir=folder, prefix="settings.courier-", suffix=".bak",
                                         delete=False) as copy:
            copy.write(original)
            backup = copy.name
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".courier-", delete=False) as tmp:
        tmp.write(data)
    try:
        check(snapshot(path) == original, "Settings changed during setup")
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {"configured": action == "enable", "changed": True, "backup": backup}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "enable", "remove"])
    args = parser.parse_args()
    try:
        check(os.name == "nt", "Requires Windows")
        print(json.dumps(configure(Path.home(), args.action)))
    except (ValueError, OSError, TypeError) as exc:
        parser.exit(1, f"Courier hook setup stopped. {exc}\n")
