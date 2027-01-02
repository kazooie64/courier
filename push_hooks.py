"""Opt-in Claude Code receiver for the installed Windows Courier skill."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

ACTIONS = ("enable", "check", "remove", "enable-wake", "check-wake", "remove-wake")


def check(ok, message):
    if not ok:
        raise ValueError(message)


def unique(items):
    obj = dict(items)
    check(len(obj) == len(items), "Duplicate JSON fields in Claude settings")
    return obj


def registration(home, wake=False):
    script = home / ".claude/skills/courier/scripts" / ("idle_wake.py" if wake else "active_inbox.py")
    python = Path(sys.executable).resolve(strict=True)
    for path in (script, script.with_name("push_identity.py")):
        check(path.is_file() and path.resolve() == path and path.stat().st_nlink == 1,
              "Install the Claude skill first")
    def quote(p):
        value = p.as_posix()
        check(not any(ord(c) < 32 or c in "\u2018\u2019\u201a\u201b" for c in value),
              "Unsupported path in hook command")
        return "'" + value.replace("'", "''") + "'"
    command = f"& {quote(python)} -I -B -X utf8 {quote(script)}"
    if wake:
        # PowerShell normally maps a native nonzero code to 1. Claude needs
        # exactly 2 for asyncRewake. A missing Python file also exits 2.
        command = (f"$mail = {command} 2>$null; "
                   "if ($LASTEXITCODE -eq 2 -and $mail -and "
                   "([string](@($mail)[0])).StartsWith('Courier correspondence')) "
                   "{ $mail; exit 2 }; exit 0")
        return {"hooks": [dict(type="command", shell="powershell", command=command,
                               asyncRewake=True, timeout=86400)]}
    command += " --hook"
    return {"hooks": [dict(type="command", shell="powershell", command=command, timeout=15)]}


def snapshot(path):
    if not os.path.lexists(path):
        return None
    check(path.is_file() and path.resolve() == path and path.stat().st_nlink == 1,
          "Refusing linked or redirected settings")
    return path.read_bytes()


def configure(home, action):
    check(action in ACTIONS, "Unknown action")
    operation = action.split("-")[0]
    folder = home / ".claude"
    check(folder.resolve() == folder and folder.is_dir()
          and Path(os.environ.get("CLAUDE_CONFIG_DIR", folder)).resolve() == folder,
          "Use the default Claude profile")
    path = folder / "settings.json"
    original = snapshot(path)
    settings = json.loads(original if original is not None else b"{}", object_pairs_hook=unique)
    check(isinstance(settings, dict), "Invalid Claude settings")
    if operation != "remove":
        check(not settings.get("disableAllHooks"), "Claude hooks are disabled. Settings unchanged")
    hooks = settings.setdefault("hooks", {})
    check(isinstance(hooks, dict), "Invalid Claude hooks")
    changed = False
    events = []
    if action != "remove-wake":
        events.extend([("PostToolUse", "active_inbox.py"), ("Stop", "active_inbox.py")])
    if action.endswith("-wake") or action == "remove":
        events.append(("Stop", "idle_wake.py"))
    for event, script in events:
        if operation == "remove" and event not in hooks:
            continue
        values = hooks.setdefault(event, [])
        check(isinstance(values, list), "Invalid Claude event")
        matches = [v for v in values if script in json.dumps(v).lower()]
        if operation == "remove" and not matches:
            continue
        group = registration(home, script == "idle_wake.py")
        check(not matches or matches == [group], "Review the existing Courier hook. Settings unchanged")
        if operation == "remove":
            values.remove(group)
            if not values:
                del hooks[event]
            changed = True
        elif operation == "enable" and not matches:
            values.append(group)
            changed = True
        elif operation == "check":
            check(matches, "Active inbox hooks are not enabled")
    if not changed:
        return {"configured": operation != "remove", "changed": False}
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
    return {"configured": operation == "enable", "changed": True, "backup": backup}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=ACTIONS)
    args = parser.parse_args()
    try:
        check(os.name == "nt", "Requires Windows")
        print(json.dumps(configure(Path.home(), args.action)))
    except (ValueError, OSError, TypeError) as exc:
        parser.exit(1, f"Courier hook setup stopped. {exc}\n")
