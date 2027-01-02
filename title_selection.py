"""Offline title resolution for the direct, recipient-only CLI."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from uuid import UUID

from chat_selection import Selection, absolute_path, canonical_id, ensure, folder, metadata, private_root, project_path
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


def _snapshot_lines(stream, length):
    # Bound the read even when an agent is continuously appending to the file.
    while length:
        line = stream.readline(length)
        ensure(line, "Claude inventory changed during lookup")
        length -= len(line)
        yield line


def claude_title(path, cache, requested, *, growing=False):
    # Read one record at a time. Never print or retain other conversations.
    before = stamp(path)
    key = path, requested
    cached = cache.pop(key, None)
    if cached and cached[0] == before:
        cache[key] = cached
        return cached[1:]
    title = cwd = foreign = None
    last_owner = None
    last_is_sidechain = has_foreign = False
    evidence = hashlib.sha256()
    with path.open("rb") as stream:
        for line in _snapshot_lines(stream, before[2]):
            ensure(line.endswith(b"\n"), "Incomplete Claude record. Retry discovery when idle")
            evidence.update(line)
            if not line.strip():
                continue
            row = json.loads(line, object_pairs_hook=unique_fields) if growing else json.loads(line)
            ensure(isinstance(row, dict), "Incomplete Claude metadata")
            kind = row.get("type")
            if kind in ("custom-title", "agent-name"):
                label = row.get("customTitle" if kind == "custom-title" else "agentName")
                ensure(isinstance(label, str), "Invalid Claude title metadata. Narrow with --project")
                last_owner = row.get("sessionId")
                last_is_sidechain = row.get("isSidechain")
                if last_owner != path.stem:
                    has_foreign = True
                    if label == requested:
                        ensure(canonical_id(last_owner) and not row.get("isSidechain")
                               and foreign in (None, last_owner), "Conflicting Claude title owners")
                        foreign = last_owner
                    continue
                title = label
            if cwd is None and kind in ("user", "assistant"):
                cwd = row.get("cwd")
    after = stamp(path)
    if growing and after[:2] == before[:2] and after[2] > before[2]:
        # Only the old prefix is evidence. The active inbox rechecks the
        # selected UUID, live name and new rows before offering anything.
        check = hashlib.sha256()
        with path.open("rb") as stream:
            for line in _snapshot_lines(stream, before[2]):
                check.update(line)
        final = stamp(path)
        ensure(final[:2] == before[:2] and final[2] >= after[2]
               and check.digest() == evidence.digest(), "Claude inventory changed during lookup")
    else:
        ensure(after == before, "Claude inventory changed during lookup")
    if foreign:
        ensure(canonical_id(path.stem) and last_owner == path.stem and title and title.strip()
               and title != requested and not last_is_sidechain,
               "Unresolved foreign Claude title")
        return title, cwd, (foreign, digest(json.dumps([path.stem, before[:2], evidence.hexdigest()])))
    if not has_foreign and title != requested:
        cache[key] = before, title, cwd, None
    return title, cwd, None


def claude_match(title, project, cache, *, growing=False):
    root = private_root()
    dirs = [folder(project)] if project else root.iterdir()
    matches, witnesses = [], []
    for directory in dirs:
        ensure(not directory.is_symlink() and not directory.is_junction(),
               "Redirected Claude directory. Narrow with --project")
        if directory.is_file():
            continue
        for path in directory.iterdir():
            if path.suffix != ".jsonl":
                continue
            try:
                UUID(path.stem)
            except ValueError:
                continue  # e.g. agent-*.jsonl
            name, cwd, foreign = claude_title(path, cache, title, growing=growing)
            if foreign:
                witnesses.append((directory, cwd, *foreign))
            if name != title:
                continue
            ensure(canonical_id(path.stem) and isinstance(cwd, str), "Incomplete matching session")
            first = absolute_path(cwd)
            record = metadata(path, project, named=True, expected_first=first, inbox=growing)
            origin = absolute_path(record.get("relocation", {}).get("project", cwd))
            ensure(record["title"] == title, "Claude title changed during selection")
            matches.append((origin, path, record, first))
    origin, path, record, first = single(matches)
    for directory, cwd, owner, _ in witnesses:
        ensure(directory == path.parent and owner == record["session"]
               and (cwd is None or absolute_path(cwd) == first),
               "Foreign Claude title has no verified owner in this project")
    if witnesses:
        evidence = sorted(item[-1] for item in witnesses)
        if growing:
            record["witnesses"] = digest(json.dumps(evidence))
        if "relocation" in record:
            evidence = [record["ownership"], evidence]
        record["ownership"] = digest(json.dumps(evidence))
    return origin, path, record


def unique_fields(pairs):
    result = dict(pairs)
    ensure(len(result) == len(pairs), "Ambiguous Codex history fields")
    return result


def codex_history(path, session, origin, previous):
    """Validate every session header. Only an unchanged prefix can reuse prior checks."""
    before = stamp(path)
    digestor = hashlib.sha256()
    with path.open("rb") as stream:
        if previous:
            ensure(before[:2] == previous["identity"], "Codex history replaced")
            remaining = previous["size"]
            while remaining:
                block = stream.read(min(remaining, 1024 * 1024))
                ensure(block, "Codex history truncated")
                digestor.update(block)
                remaining -= len(block)
            ensure(digestor.hexdigest() == previous["fingerprint"], "Codex history changed")
        found = previous is not None
        for line in stream:
            ensure(line.endswith(b"\n"), "Incomplete Codex history")
            digestor.update(line)
            row = json.loads(line, object_pairs_hook=unique_fields)
            ensure(isinstance(row, dict) and isinstance(row.get("type"), str),
                   "Malformed Codex history")
            if row["type"] == "session_meta":
                payload = row.get("payload")
                ensure(isinstance(payload, dict) and payload.get("id") == session
                       and isinstance(payload.get("cwd"), str)
                       and project_path(payload["cwd"]) == origin,
                       "Codex session metadata does not match the selected ID and project")
                found = True
            ensure(found, "Missing initial Codex session metadata")
        ensure(found and stream.tell() == before[2] and stamp(path) == before,
               "Missing or unstable Codex history")
    return dict(session=session, identity=before[:2], size=before[2],
                modified=before[3], fingerprint=digestor.hexdigest())


def codex_match(title, project, previous=None):
    root = Path.home() / ".codex"
    db_path = plain(root / "state_5.sqlite")
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        rows = db.execute("SELECT id,cwd,rollout_path,history_mode FROM threads "
                          "WHERE archived=0 AND name COLLATE BINARY=?", (title,)).fetchall()
    matches = []
    for session, cwd, raw, mode in rows:
        cwd = absolute_path(cwd)
        if project and cwd != project:
            continue
        matches.append((session, project_path(cwd), raw, mode))
    session, origin, raw, mode = single(matches)
    ensure(canonical_id(session) and mode == "paginated"
           and isinstance(raw, str), "Codex receiver needs a supported local history")
    path = plain(absolute_path(raw))
    ensure(path.is_absolute() and path.is_relative_to(root / "sessions")
           and path.name.endswith(session + ".jsonl"), "Unexpected Codex history path")
    return origin, path, codex_history(path, session, origin, previous)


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
            project = project_path(self.args.project) if self.args.project is not None else None
            if self.args.to == "claude":
                ensure(project is None or absolute_path(self.args.project) == project,
                       "Redirected project unavailable")
                return claude_match(self.args.title, project, self.cache)
            return codex_match(self.args.title, project, getattr(self, "record", None))
        except (ValueError, OSError, sqlite3.Error, TypeError) as exc:
            raise Halt("Incomplete provider metadata or history. Check profile access and --project") from exc

    def check(self, *, receipt=False):
        project, path, record = self.lookup()
        stat = self.project.stat()
        ensure((project, path, record["session"]) == (self.project, self.path, self.session)
               and self.project_key == (stat.st_dev, stat.st_ino),
               "Selected recipient or project changed. Check the exact title again")
        if receipt:
            # The queue must append to the verified original. Pin that new snapshot
            # for the final check after recording the linked answer.
            ensure(self.args.to == "codex" and record["size"] > self.record["size"],
                   "Missing new Codex receiver evidence")
            self.record = record
        else:
            ensure(record == self.record, "Recipient history changed")

    def check_receipt_owner(self, identity, data):
        super().check_receipt_owner(identity, data)
        # Re-resolve the owner and every competing title against the received bytes.
        project, path, record = self.lookup()
        info = project.stat()
        ensure(project == self.project and path == self.path and record["session"] == self.session
                and (info.st_dev, info.st_ino) == self.project_key
                and record.get("relocation") == self.record.get("relocation")
                and record.get("ownership") == self.record.get("ownership")
                and record["identity"] == identity and record["fingerprint"] == hashlib.sha256(data).hexdigest(),
               "Claude receipt owner changed")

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
