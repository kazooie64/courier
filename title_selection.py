"""Offline title resolution for the direct, recipient-only CLI."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from uuid import UUID

from chat_selection import Selection, ensure, folder, metadata, private_root, project_path
from dispatch_attempt import Halt, digest


def single(items):
    ensure(items, "No accessible exact title. Check spelling, profile and project")
    ensure(len(items) == 1, "Ambiguous title. Specify --project or give one chat a unique title")
    return items[0]


def plain(path):
    ensure(path.is_file() and not path.is_symlink() and path.resolve(strict=True) == path
           and path.stat().st_nlink == 1, "Incomplete or redirected session index or history")
    return path


def stamp(path):
    stat = plain(path).stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def claude_title(path, cache):
    # Read one record at a time. Never print or retain other conversations.
    before = stamp(path)
    if path in cache and cache[path][0] == before:
        return cache[path][1:]
    title = cwd = None
    with path.open("rb") as stream:
        for line in stream:
            ensure(line.endswith(b"\n"), "Incomplete Claude record. Retry discovery when idle")
            if not line.strip():
                continue
            row = json.loads(line)
            ensure(isinstance(row, dict), "Incomplete Claude metadata")
            kind = row.get("type")
            if kind in ("custom-title", "agent-name"):
                title = row.get("customTitle" if kind == "custom-title" else "agentName")
                ensure(row.get("sessionId") == path.stem and isinstance(title, str),
                       "Invalid Claude title metadata. Narrow with --project")
            if cwd is None and kind in ("user", "assistant"):
                cwd = row.get("cwd")
    ensure(stamp(path) == before, "Claude inventory changed during lookup")
    cache[path] = before, title, cwd
    return title, cwd


def claude_match(title, project, cache):
    root = private_root()
    dirs = [folder(project)] if project else root.iterdir()
    matches = []
    for directory in dirs:
        ensure(not directory.is_symlink() and not directory.is_junction(),
               "Redirected Claude directory. Narrow with --project")
        if directory.is_file():
            continue
        for path in directory.iterdir():
            if path.suffix != ".jsonl":
                continue
            try:
                session = str(UUID(path.stem))
            except ValueError:
                continue  # e.g. agent-*.jsonl
            name, cwd = claude_title(path, cache)
            if name != title:
                continue
            ensure(session == path.stem and isinstance(cwd, str), "Incomplete matching session")
            origin = project_path(Path(cwd))
            ensure(folder(origin) == directory, "Claude session project mismatch")
            if project and project != origin:
                continue
            record = metadata(path, origin)
            ensure(record["title"] == title, "Claude title changed during selection")
            matches.append((origin, path, record))
    return single(matches)


def codex_match(title, project):
    root = Path.home() / ".codex"
    db_path = plain(root / "state_5.sqlite")
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        rows = db.execute("SELECT id,cwd,rollout_path,history_mode FROM threads "
                          "WHERE archived=0 AND name COLLATE BINARY=?", (title,)).fetchall()
    matches = []
    for session, cwd, raw, mode in rows:
        ensure(isinstance(cwd, str) and Path(cwd).is_absolute(), "Missing Codex project")
        if project and Path(cwd) != project:
            continue
        matches.append((session, project_path(Path(cwd)), raw, mode))
    session, origin, raw, mode = single(matches)
    ensure(isinstance(session, str) and str(UUID(session)) == session and mode == "paginated"
           and isinstance(raw, str), "Codex receiver needs a supported local history")
    path = plain(Path(raw.removeprefix("\\\\?\\")))
    ensure(path.is_absolute() and path.is_relative_to(root / "sessions")
           and path.name.endswith(session + ".jsonl"), "Unexpected Codex history path")
    stat = path.stat()
    with path.open("rb") as stream:
        if stat.st_size:
            stream.seek(-1, os.SEEK_END)
            ensure(stream.read() == b"\n", "Incomplete Codex history")
    return origin, path, dict(session=session, identity=(stat.st_dev, stat.st_ino),
                              size=stat.st_size, modified=stat.st_mtime_ns)


class Destination(Selection):
    new = False

    def __init__(self, args):
        self.args = args
        # In-memory only. Re-enumerate every time and fully verify the selected file.
        self.cache = {}
        self.project, self.path, self.record = self.lookup()
        self.session = self.record["session"]
        stat = self.project.stat()
        self.project_key = stat.st_dev, stat.st_ino

    def lookup(self):
        try:
            private_root()
            project = project_path(self.args.project) if self.args.project else None
            if self.args.to == "claude":
                return claude_match(self.args.title, project, self.cache)
            return codex_match(self.args.title, project)
        except (ValueError, OSError, sqlite3.Error, TypeError) as exc:
            raise Halt("Incomplete provider metadata or history. Check profile access and --project") from exc

    def check(self):
        result = self.lookup()
        stat = self.project.stat()
        ensure(result == (self.project, self.path, self.record)
               and self.project_key == (stat.st_dev, stat.st_ino),
               "Selected recipient or project changed. Check the exact title again")

    def scope(self, body):
        args = self.args
        sender = "codex" if args.to == "claude" else "claude"
        summary = dict(sender="invoking caller", sender_provider=sender, recipient=args.to,
                       endpoints={args.to: self.session}, project=str(self.project),
                       mode="direct", kind=args.kind, payload_sha256=digest(body),
                       reply_to=args.reply_to, reply_destination="caller stdout",
                       turns={p: int(p == args.to) for p in ("codex", "claude")})
        # The same request resolves to the same attempt across process restarts.
        summary["request_id"] = args.request_id or digest(json.dumps(summary, sort_keys=True))[:24]
        return summary
