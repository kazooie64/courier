"""Recipient pins for the local Claude inbox. No CLI launches or transcript writes."""
import hashlib
import os
from pathlib import Path
import time

import async_delivery
import chat_selection as cs
import title_selection as titles
from chat_selection import ensure
from dispatch_attempt import Halt
from local_routes import claude_hint


class Replaced(Halt):
    """A verified main-session event has a different process or title."""


def _retry(read):
    # No side effects to retry here. Only incomplete snapshots are transient.
    for delay in (0.04, 0.12, 0.24, None):
        try:
            return read()
        except Halt as exc:
            if delay is None or not str(exc).startswith((
                    "Incomplete Claude record", "Incomplete Claude history",
                    "Claude inventory changed during lookup", "Incomplete Codex history",
                    "Missing or unstable Codex history")):
                raise
            time.sleep(delay)


def _project(value):
    path = cs.absolute_path(value)
    ensure(cs.local_cwd(str(path)) and cs.project_path(path) == path, "Invalid inbox project")
    return path


def _key(project):
    info = project.stat()
    return [info.st_dev, info.st_ino]


def sender(provider, current_claude=None):
    cs.private_root()
    cwd = _project(Path.cwd())
    if provider == "codex":
        ensure(current_claude is None, "Conflicting sender context")
        info, record = _retry(lambda: async_delivery.origin(cwd))
        session = info["id"]
    else:
        ensure(provider == "claude", "Unknown inbox sender")
        session = claude_hint(current_claude)
        path = cs.folder(cwd) / (session + ".jsonl")
        if not path.exists():
            # Claude can run the tool from a subdirectory of the launch project.
            paths = [root / (session + ".jsonl") for root in cs.private_root().iterdir()
                     if root.is_dir() and not root.is_symlink() and not root.is_junction()
                     and (root / (session + ".jsonl")).is_file()]
            path = titles.single(paths)
            cwd, _, _ = cs.relocated_project(path, None)
            ensure(Path.cwd().is_relative_to(cwd), "Run from the Claude sender project")
        record = _retry(lambda: cs.metadata(path, cwd, named=True))
    return dict(provider=provider, session=session, project=str(cwd),
                project_key=_key(cwd), identity=list(record["identity"]))


def recipient(title, project=None):
    ensure(isinstance(title, str) and title.strip(), "Exact recipient name required")
    scope = _project(project) if project is not None else None
    origin, path, record = _retry(lambda: titles.claude_match(title, scope, {}, growing=True))
    origin = _project(origin)
    cs.unique_transcript(path)
    active = cs.relocated_project(path, origin, allow_absent=True)
    if active:
        ensure(active[1] == title, "Claude session title changed")
    if record.get("relocation") and not record["relocation"].get("deferred"):
        ensure(active and active[2] == record["relocation"], "Claude owner changed")
    return dict(session=record["session"], title=title, project=str(origin),
                scope=str(scope) if scope else None, path=str(path), project_key=_key(origin),
                identity=list(record["identity"]), size=record["size"],
                fingerprint=record["fingerprint"], witnesses=record.get("witnesses"),
                process=active[2] if active else None)


def _history(record, path):
    before = titles.stamp(path)
    size = record["size"]
    ensure(list(before[:2]) == record["identity"] and before[2] >= size > 0,
           "Claude inbox transcript replaced or truncated")
    h = hashlib.sha256()
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        ensure((info.st_dev, info.st_ino) == before[:2], "Claude transcript changed")
        remaining = size
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            ensure(chunk, "Claude transcript truncated")
            h.update(chunk)
            remaining -= len(chunk)
        ensure(h.hexdigest() == record["fingerprint"], "Original Claude history changed")
        # Only validate the appended tail. No large transcript parsing on a hook.
        for line in titles._snapshot_lines(stream, before[2] - size):
            ensure(line.endswith(b"\n"), "Incomplete Claude history")
            for row in cs.rows(line):
                kind = row.get("type")
                if kind not in ("user", "assistant", "agent-name", "custom-title"):
                    continue
                ensure(row.get("sessionId") == record["session"] and not row.get("isSidechain"),
                       "Claude inbox owner changed")
                if kind in ("user", "assistant"):
                    ensure(cs.local_cwd(row.get("cwd")), "Invalid appended Claude location")
                else:
                    field = "agentName" if kind == "agent-name" else "customTitle"
                    ensure(row.get(field) == record["title"], "Claude inbox title changed")
    after = titles.stamp(path)
    ensure(after == before or (after[:2] == before[:2] and after[2] > before[2]),
           "Claude inbox evidence changed")


def verify(record, event=None):
    """Check the original preview at admission or the actual main session at handoff."""
    sid = record["session"]
    ensure(cs.canonical_id(sid), "Invalid Claude inbox ID")
    origin = _project(record["project"])
    path = cs.folder(origin) / (sid + ".jsonl")
    ensure(path == cs.absolute_path(record["path"]) and _key(origin) == record["project_key"],
           "Wrong Claude inbox project")
    if event is None:
        current = recipient(record["title"], record["scope"])
        ensure(all(current[k] == record[k] for k in ("session", "project", "identity",
                                                       "project_key", "path", "witnesses")),
               "Recipient changed since preview")
        process = current["process"]
    else:
        ensure(event.get("hook_event_name") in ("PostToolUse", "Stop")
               and not event.get("agent_id") and not event.get("agent_transcript_path")
               and event.get("session_id") == sid and cs.absolute_path(event.get("transcript_path")) == path
               and _project(event.get("cwd")).is_relative_to(origin), "Wrong Claude hook context")
        _, name, process = cs.relocated_project(path, origin)
        if isinstance(name, str) and name.strip() and name != record["title"]:
            raise Replaced("Claude session renamed")
    if record["process"] and record["process"] != process:
        if event is not None:
            raise Replaced("Claude process changed")
        raise Halt("Claude process changed")
    if event is not None:
        ensure(name == record["title"], "Wrong Claude session title")
    _history(record, path)
