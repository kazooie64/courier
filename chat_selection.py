"""Project-scoped Claude Code discovery and direct metadata access checks."""
import hashlib
import json
import os
from pathlib import Path
import re
from uuid import UUID

from dispatch_attempt import Halt, digest


def ensure(condition, reason):
    if not condition:
        raise Halt(reason)


def canonical_id(value):
    """Provider and queue IDs must already be canonical, non-nil UUID strings."""
    if not isinstance(value, str):
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return parsed.int != 0 and str(parsed) == value


def queue_ack(output, target):
    # Codex 0.179.0 ends the acknowledgment with a period. Keep older output valid.
    match = re.fullmatch(r"Queued message (\S+) for thread (\S+)", output.strip().removesuffix("."))
    if match and canonical_id(match[1]) and canonical_id(target) and match[2] == target:
        return match[1]
    return None


def absolute_path(value):
    """Accept normal and extended drive/UNC paths, never arbitrary device names."""
    ensure(isinstance(value, (str, Path)), "Expected an absolute filesystem path")
    if os.name != "nt":
        path = Path(value)
        ensure(path.is_absolute(), "Use an absolute filesystem path")
        return path
    raw = str(value).replace("/", "\\")
    if raw.startswith("\\\\?\\"):
        tail = raw[4:]
        if tail[:4].upper() == "UNC\\":
            raw = "\\\\" + tail[4:]
        else:
            ensure(re.match(r"^[A-Za-z]:\\", tail), "Unsupported Windows namespace")
            raw = tail
    if raw.startswith("\\\\"):
        parts = raw[2:].split("\\")
        ensure(len(parts) >= 2 and parts[0] and parts[1]
               and parts[1].lower() not in ("pipe", "mailslot"), "Invalid UNC path")
    else:
        ensure(re.match(r"^[A-Za-z]:\\", raw), "Use an absolute Windows drive or UNC path")
        parts = raw[3:].split("\\")
    # Stripping the extended prefix must not silently change filename semantics.
    ensure(all(not part.endswith((" ", ".")) and ":" not in part
               and not os.path.isreserved(part) for part in parts if part),
           "Unsafe or ambiguous Windows path component")
    path = Path(raw)
    ensure(path.is_absolute(), "Use an absolute filesystem path")
    return path


def project_path(value):
    path = absolute_path(value)
    ensure(path.is_dir(), "Use an accessible absolute project path")
    return absolute_path(path.resolve(strict=True))


def private_root():
    home = Path.home()
    for key, default in (("CODEX_HOME", ".codex"), ("CLAUDE_CONFIG_DIR", ".claude")):
        if key in os.environ:
            ensure(Path(os.environ[key]).resolve() == (home / default).resolve(),
                   "Only default profiles supported")
    root = home / ".claude" / "projects"
    ensure(root.resolve() == home.resolve() / ".claude" / "projects",
           "Redirected profile unavailable")
    return root


def storage_name(project):
    return Path(re.sub("[^a-zA-Z0-9]", "-", str(project)))


def folder(project):
    path = private_root() / storage_name(project)
    ensure(path.resolve() == path, "Redirected project unavailable")
    return path


def read_file(path):
    ensure(not path.is_symlink() and path.is_file() and path.resolve() == path,
           "Missing or redirected Claude session")
    stat = path.stat()
    ensure(stat.st_nlink == 1, "Linked session unavailable")
    data = path.read_bytes()
    ensure(not data or data.endswith(b"\n"), "Incomplete Claude history")
    return (stat.st_dev, stat.st_ino), data


def rows(data):
    for line in data.splitlines():
        if line.strip():
            row = json.loads(line, object_pairs_hook=unique_fields)
            ensure(isinstance(row, dict), "Unknown Claude history format")
            yield row


def matches(row, project, session):
    return (row.get("sessionId") == session and not row.get("isSidechain")
            and isinstance(row.get("cwd"), str) and absolute_path(row["cwd"]) == project)


def local_cwd(value):
    """Validate later session locations lexically. Never access those directories."""
    if not isinstance(value, str) or "\x00" in value:
        return False
    path = absolute_path(value)
    return ".." not in path.parts and (os.name != "nt" or bool(re.fullmatch("[a-zA-Z]:", path.drive)))


RELOCATION = ("Cannot verify the relocated Claude project. Check the exact title and open "
              "the original interactive chat in its storage project before previewing again.")


def unique_transcript(path):
    # Probe only the exact UUID elsewhere. Do not read another project's chats.
    for directory in private_root().iterdir():
        if directory == path.parent:
            continue
        ensure(not directory.is_symlink() and not directory.is_junction(), RELOCATION)
        if directory.is_dir():
            try:
                (directory / path.name).lstat()
            except FileNotFoundError:
                continue
            raise Halt("Duplicate Claude session UUID in another project")


def relocated_project(path, scope, *, allow_absent=False):
    root = private_root().parent / "sessions"
    if allow_absent and not os.path.lexists(root):
        return None
    ensure(root.is_dir() and root.resolve() == root and not root.is_junction(), RELOCATION)
    candidates = []
    for file in root.iterdir():
        if file.suffix.lower() != ".json" or not file.stem.isdecimal():
            continue
        ensure(not file.is_symlink() and file.resolve() == file and file.is_file()
               and file.stat().st_nlink == 1 and file.stat().st_size <= 1048576, RELOCATION)
        raw = file.read_bytes()
        item = json.loads(raw, object_pairs_hook=unique_fields)
        ensure(isinstance(item, dict), RELOCATION)
        if item.get("sessionId") != path.stem:
            try:
                alias = UUID(str(item.get("sessionId")))
            except ValueError:
                continue
            ensure(str(alias) != path.stem, RELOCATION)
            continue
        pid = item.get("pid")
        ensure(type(pid) is int and pid > 0 and str(pid) == file.stem
               and item.get("kind") == "interactive" and local_cwd(item.get("cwd")), RELOCATION)
        project = absolute_path(item["cwd"])
        ensure((scope is None or project == scope) and storage_name(project) == Path(path.parent.name)
               and folder(project) == path.parent
               and project_path(project) == project, RELOCATION)
        # Heartbeat writes can replace the registry file without changing its owner.
        pin = dict(pid=pid, project=str(project))
        if "startedAt" in item:
            start = item["startedAt"]
            ensure((type(start) is int and start > 0) or
                   (isinstance(start, str) and start.strip()), RELOCATION)
            pin["startedAt"] = start
        candidates.append((project, item.get("name"), pin))
    if allow_absent and not candidates:
        return None
    ensure(len(candidates) == 1, RELOCATION)
    unique_transcript(path)
    return candidates[0]


def unique_fields(pairs):
    result = dict(pairs)
    ensure(len(result) == len(pairs), RELOCATION)
    return result


def metadata(path, project, *, named=False, expected_first=None, inbox=False):
    session = path.stem
    ensure(canonical_id(session), "Invalid Claude session ID")
    identity, data = read_file(path)
    title = None
    last = relocation = None
    owned = False
    for row in rows(data):
        if row.get("type") in ("user", "assistant"):
            if named and last is None:
                first = absolute_path(row.get("cwd"))
                ensure(expected_first is None or first == expected_first, "Claude origin changed during selection")
                # Compare the forward encoding only. Never reconstruct a path from the slug.
                if storage_name(first) != Path(path.parent.name):
                    ensure(local_cwd(row["cwd"]), RELOCATION)
                    active = relocated_project(path, project, allow_absent=inbox)
                    if active is None:
                        # A closed chat can only reserve mail. No launch, file
                        # access or handoff is permitted with this evidence.
                        ensure(project is not None and local_cwd(str(project))
                               and folder(project) == path.parent and project_path(project) == project,
                               "Specify the moved chat's storage project for a deferred inbox")
                        relocation = dict(project=str(project), deferred=True)
                        expected_title = None
                    else:
                        project, expected_title, relocation = active
                else:
                    ensure((project is None or project == first) and project_path(first) == first
                           and folder(first) == path.parent, "Claude session project mismatch")
                    project = first
            if named and (last is not None or relocation):
                ensure(row.get("sessionId") == session and not row.get("isSidechain")
                       and local_cwd(row.get("cwd")), "Invalid Claude history identity or location")
            else:
                ensure(row.get("sessionId") == session and not row.get("isSidechain")
                       and isinstance(row.get("cwd"), str) and absolute_path(row["cwd"]).is_absolute()
                       and (last is not None or matches(row, project, session)),
                       "Session identity or project mismatch")
            if relocation and not row.get("isMeta") and matches(row, project, session):
                owned = True
            last = row
        elif row.get("type") in ("custom-title", "agent-name"):
            field = "customTitle" if row["type"] == "custom-title" else "agentName"
            ensure(row.get("sessionId") == session and isinstance(row.get(field), str)
                   and (not named or not row.get("isSidechain")),
                   "Invalid title metadata")
            title = row[field]
    ensure(last and (named or matches(last, project, session)), "Missing or mismatched current project")
    result = dict(session=session, title=title, identity=identity, size=len(data),
                  fingerprint=hashlib.sha256(data).hexdigest())
    if relocation:
        ensure(owned and title and title.strip()
               and (relocation.get("deferred") or expected_title == title), RELOCATION)
        result["relocation"] = relocation
        result["ownership"] = digest(json.dumps([session, title, relocation], sort_keys=True))
    return result


def inventory(project, *, named=False):
    directory = folder(project)
    try:
        directory.stat()
    except FileNotFoundError:
        return [], 0
    chats, skipped = [], 0
    for path in directory.iterdir():
        if path.suffix != ".jsonl":
            continue
        try:
            if str(UUID(path.stem)) == path.stem:
                chats.append(metadata(path, project, named=named))
        except (ValueError, OSError, Halt):
            skipped += 1
    return chats, skipped


def thread_hint():
    try:
        return str(UUID(os.environ["CODEX_THREAD_ID"]))
    except (KeyError, ValueError):
        raise Halt("Codex metadata hint unavailable. Run inside a supported Codex host") from None


def read_metadata(send, get, target):
    send("initialize", {"clientInfo": {"name": "courier", "version": "0.4.0"}}, 1)
    for step in (1, 2):
        event = get()
        while "id" not in event:
            event = get()
        ensure(event["id"] == step and "result" in event and "error" not in event,
               "Codex thread metadata unavailable")
        if step == 1:
            send("initialized", {}, None)
            send("thread/read", {"threadId": target, "includeTurns": False}, 2)
    return event["result"]["thread"]


def verify_metadata(thread, hint, cwd):
    ensure(isinstance(thread, dict) and thread.get("id") == hint
           and thread.get("cwd") and project_path(thread["cwd"]) == cwd
           and not thread.get("archived") and not thread.get("turns"),
           "Codex metadata or project mismatch")


class Selection:
    def __init__(self, args):
        self.args = args
        self.hint = thread_hint()
        self.cwd = project_path(Path.cwd())
        self.project = project_path(args.project)
        self.new = args.new_claude is not None
        self.record = self.resolve()
        self.session = self.record["session"]
        self.path = folder(self.project) / (self.session + ".jsonl")
        self.binding = digest(json.dumps([self.hint, str(self.cwd), str(self.project),
                                          self.record, self.new], sort_keys=True))

    def resolve(self):
        directory = folder(self.project)
        if self.new:
            session = str(self.args.new_claude)
            ensure(self.args.new_claude.version == 4, "Choose a fresh random UUID v4")
            root = private_root()
            try:
                root.stat()
            except FileNotFoundError:
                pass
            else:
                for sub in root.iterdir():
                    ensure(not sub.is_symlink() and not sub.is_junction(), "Redirected profile entry")
                    if sub.is_dir():
                        try:
                            (sub / (session + ".jsonl")).lstat()
                        except FileNotFoundError:
                            continue
                        raise Halt("Claude UUID already used")
            return dict(session=session, size=0)
        if self.args.claude_title is None:
            return metadata(directory / (str(self.args.claude) + ".jsonl"), self.project)
        chats, skipped = inventory(self.project)
        name = self.args.claude_title.strip().casefold()
        found = [c for c in chats if name and (c["title"] or "").casefold() == name]
        ensure(not skipped and len(found) == 1, "Missing, ambiguous or incomplete title. Select UUID")
        return found[0]

    def check(self):
        ensure(thread_hint() == self.hint and project_path(self.args.project) == self.project
               and self.resolve() == self.record, "Metadata hint or selected chat changed. Refresh selection")

    def check_receipt_owner(self, identity, data):
        size = self.record["size"]
        ensure(self.new or (identity == self.record["identity"]
                            and hashlib.sha256(data[:size]).hexdigest() == self.record["fingerprint"]),
               "Claude transcript changed")

    def receipt(self, prompt, attempt):
        identity, data = read_file(self.path)
        size = self.record["size"]
        self.check_receipt_owner(identity, data)
        users = [row for row in rows(data[size:]) if row.get("type") == "user"]
        ensure(len(users) == 1 and matches(users[0], self.project, self.session)
               and not users[0].get("isMeta"), "Missing or ambiguous receiver evidence")
        msg = users[0].get("message", {})
        content = msg.get("content")
        ensure(msg.get("role") == "user" and
               (content == prompt or content == [{"type": "text", "text": prompt}]),
               "Receiver input did not match")
        attempt.update("uncertain", delivery="receipt_verified", receipt_id=attempt.id,
                       receipt_size=len(data), receipt_hash=hashlib.sha256(data).hexdigest())
