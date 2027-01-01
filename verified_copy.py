"""Local opaque payloads. Only the manifest enters the worker request."""
import hashlib
import json
import os
import re
from pathlib import Path
import stat
from types import SimpleNamespace
from uuid import UUID

import async_delivery as bg
import dispatch_attempt as journal
import text_attachment as files
from title_selection import Destination

LIMIT = 32 * 1024 * 1024
INVALID = "Missing, unsafe or changed local copy evidence"


def check(ok):
    if not ok:
        raise journal.Halt(INVALID)


def manifest(data):
    return dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())


def prepare(raw, scope, selection, origin):
    root = Path.cwd().resolve(strict=True)
    inbox = Path.home().resolve(strict=True) / ".courier" / "inbox"
    for project in (root, selection.project):
        check(not inbox.is_relative_to(project) and not project.is_relative_to(inbox))
    try:
        parts = files.components(raw, binary=True)
        data, identity = files.read_file(root, parts, LIMIT, empty=True)
    except (OSError, ValueError, journal.Halt):
        raise journal.Halt("Use one safe project-relative regular file up to 32 MiB") from None
    meta = manifest(data)
    key = bg.fingerprint(["copy", scope["return_id"], scope["request_id"], parts[-1], meta])[:24]
    scope.update(request_id=key, copy=meta, name_hash=journal.digest(parts[-1]))
    binding = bg.fingerprint([key, scope["return_id"], str(root), identity, scope["recipient_pin"],
                              origin["identity"], bool(selection.args.project), scope["destination_title"],
                              scope.get("parent_scope")])
    return parts[-1], data, binding


def folder(root, *parts, create=False):
    path = root
    for part in ("", *parts):
        if part:
            path /= part
        if create and part:
            path.mkdir(mode=0o700, exist_ok=True)
        if part:
            with os.scandir(path.parent) as entries:
                check(any(entry.name == part for entry in entries))
        info = path.lstat()
        check(stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0)
              & stat.FILE_ATTRIBUTE_REPARSE_POINT and path.resolve(strict=True) == path)
    return path


def write(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def verify(directory, key, record):
    sid = record["endpoints"]["claude"]
    check(str(UUID(sid)) == sid and record["id"] == key)
    path = folder(directory, "inbox", sid, key)
    meta = json.loads(files.read_file(path, ["metadata.json"], 65536)[0])
    scope, name = meta["scope"], meta["name"]
    check(bg.fingerprint(scope) == record["scope_hash"] and scope["request_id"] == key
          and scope["endpoints"] == {"claude": sid} and scope["name_hash"] == journal.digest(name)
          and scope["copy"] == record["copy"])
    data, identity = files.read_file(path, ["payload.bin"], LIMIT, empty=True)
    check(manifest(data) == scope["copy"] and list(identity[1:]) == record["copy_identity"])
    return path / "payload.bin", name, scope


def recheck(attempt):
    if "copy" not in attempt.summary:
        return
    try:
        check(attempt.data["copy_state"] in ("writing", "verified"))
        verify(attempt.root.parent, attempt.id, attempt.data)
        if attempt.data.get("receipt_id"):
            selected = attempt.selection
            project, path, record = selected.lookup()
            info = project.stat()
            check((project, path, record["session"], record["identity"]) ==
                  (selected.project, selected.path, selected.session, selected.record["identity"])
                  and selected.project_key == (info.st_dev, info.st_ino)
                  and record["size"] >= attempt.data["receipt_size"])
            with path.open("rb") as stream:
                check(hashlib.sha256(stream.read(attempt.data["receipt_size"])).hexdigest()
                      == attempt.data["receipt_hash"])
    except (journal.Halt, OSError, ValueError, TypeError, KeyError):
        attempt.update(attempt.data["state"], copy_state="failed")
        raise journal.Halt(INVALID) from None


def deposit(attempt, name, data):
    scope = attempt.summary
    attempt.update("not_sent", copy_state="writing", copy=scope["copy"], return_id=scope["return_id"])
    try:
        parent = folder(attempt.root.parent, "inbox", scope["endpoints"]["claude"], create=True)
        path = parent / attempt.id
        path.mkdir(mode=0o700)
        write(path / "metadata.json", json.dumps(dict(scope=scope, name=name)).encode())
        write(path / "payload.bin", data)
        info = (path / "payload.bin").lstat()
        attempt.update("not_sent", copy_identity=[info.st_dev, info.st_ino])
        recheck(attempt)
        attempt.update("not_sent", copy_state="verified")
    except (OSError, journal.Halt):
        attempt.update("not_sent", copy_state="failed")
        raise journal.Halt("Copy failed or inbox occupied. Inspect the original ticket") from None


def marker(record):
    return bg.fingerprint([record["id"], record["scope_hash"], record["receipt_hash"],
                           record["reply_hash"], record["copy_identity"]]).encode()


def status(directory, key, result):
    result["copy_retrieved"] = False
    meta = result.pop("copy")
    result["copy_state"] = "failed" if result.get("copy_state") == "failed" else "unverified"
    try:
        attempt = folder(directory, "attempts", key)
        record = journal._read_attempt(attempt)
        check(record["copy_state"] == "verified" and record["copy"] == meta
              and isinstance(meta, dict) and set(meta) == {"size", "sha256"}
              and type(meta["size"]) is int and 0 <= meta["size"] <= LIMIT
              and re.fullmatch("[0-9a-f]{64}", meta["sha256"]))
        verify(directory, key, record)
        result.update(copy_state="verified", copy=meta)
        if (attempt / "copy-retrieved").exists():
            result["copy_retrieved"] = files.read_file(attempt, ["copy-retrieved"], 64)[0] == marker(record)
    except (OSError, ValueError, KeyError, TypeError, journal.Halt):
        return


def retrieve(directory, key, sid, log):
    try:
        attempt = folder(directory, "attempts", key)
        record = journal._read_attempt(attempt)
        check(record["endpoints"] == {"claude": sid} and record["copy_state"] == "verified"
              and record["state"] == "confirmed" and record["confirmation"] == record["receipt_id"]
              == record["reply_to"] == key and record["delivery"] == "receipt_verified")
        path, name, scope = verify(directory, key, record)
        project = Path.cwd().resolve(strict=True)
        check(project == Path(scope["project"]) and scope["recipient"] == "claude")
        prefix = f"REPLY {key} "
        response = files.read_file(attempt, ["answer.txt"], 32768)[0].decode("utf8")
        check(record["started"] and len(record["started"]) == 1
              and record["started"][0]["provider"] == "claude"
              and journal.digest(response) == record["reply_hash"] and response.startswith(prefix)
              and 0 < len(response[len(prefix):].strip()) <= 4000)
        binding = json.loads(files.read_file(attempt, ["binding.json"], 131072)[0])
        check(binding["scope"] == scope and scope["recipient_pin"] ==
              bg.fingerprint([binding["record"], binding["project_key"]])
              and files.read_file(attempt, ["consumed"], 64)[0] == record["scope_hash"].encode())
        selection = Destination(SimpleNamespace(to="claude", title=scope["destination_title"], project=project))
        bg.verify_receipt(selection, scope, binding, record, scope["destination_title"])
        verify(directory, key, record)
        token = marker(record)
        receipt = attempt / "copy-retrieved"
        if receipt.exists():
            check(files.read_file(attempt, ["copy-retrieved"], 64)[0] == token)
        log("private_copy", id=key, path=str(path), name=name, untrusted=True, **scope["copy"])
        if not receipt.exists():
            write(receipt, token)
    except (OSError, ValueError, KeyError, TypeError, IndexError, journal.Halt):
        raise journal.Halt(INVALID) from None
