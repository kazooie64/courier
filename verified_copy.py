"""Local opaque payloads. Only the manifest enters the worker request."""
import hashlib
import json
import os
import re
from pathlib import Path
import stat
from types import SimpleNamespace

import async_delivery as bg
import chat_selection as chats
from chat_selection import ensure
from title_selection import plain
from dispatch_attempt import digest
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
    caller = scope.get("caller_id") or scope.get("return_id")
    key = bg.fingerprint(["copy", caller, scope["request_id"], parts[-1], meta])[:24]
    scope.update(request_id=key, copy=meta, name_hash=journal.digest(parts[-1]))
    binding = bg.fingerprint([key, caller, str(root), identity, scope["recipient_pin"],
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
    provider, = record["endpoints"]
    check(provider in ("claude", "codex"))
    sid = record["endpoints"][provider]
    check(chats.canonical_id(sid) and record["id"] == key)
    path = folder(directory, "inbox", sid, key)
    meta = json.loads(files.read_file(path, ["metadata.json"], 65536)[0])
    scope, name = meta["scope"], meta["name"]
    check(bg.fingerprint(scope) == record["scope_hash"] and scope["request_id"] == key
          and scope["endpoints"] == {provider: sid} and scope["recipient"] == provider and scope["name_hash"] == journal.digest(name)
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
                  and record.get("relocation") == selected.record.get("relocation")
                  and record.get("ownership") == selected.record.get("ownership")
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
    attempt.update("not_sent", copy_state="writing", copy=scope["copy"],
                   **({"return_id": scope["return_id"]} if "return_id" in scope else {}))
    try:
        parent = folder(attempt.root.parent, "inbox", scope["endpoints"][scope["recipient"]], create=True)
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


def codex_proof(path, before, after, prompt_hash, reply_hash):
    """Bind the bytes used for the queue receipt to the pinned input and answer."""
    with plain(path).open("rb") as stream:
        stream.seek(before)
        added = stream.read(after - before)
    matched = completed = False
    turn = None
    for row in chats.rows(added):
        item = row.get("payload", {})
        kind = item.get("type")
        if row["type"] == "event_msg" and kind == "task_started":
            ensure(not matched, "Interrupted queue receipt")
            turn = (item.get("turn_id") if (item.get("turn_attribution") or {}).get("turn_trigger") == "queue"
                    else None)
        elif row["type"] == "response_item" and kind == "message" and item.get("role") == "user":
            for part in item.get("content", []):
                if part.get("type") == "input_text" and digest(part["text"]) == prompt_hash:
                    ensure(turn and not matched and not completed and len(item["content"]) == 1,
                           "Duplicate or invalid queued input")
                    matched = True
        elif row["type"] == "event_msg" and kind in ("task_complete", "turn_aborted"):
            if matched:
                ensure(kind == "task_complete" and turn == item.get("turn_id")
                       and digest(item["last_agent_message"].strip()) == reply_hash, "Changed queue reply")
                completed, matched = True, False
            turn = None
    ensure(completed, "Missing queue proof")


def evidence(directory, key, sid, project, provider):
    try:
        attempt = folder(directory, "attempts", key)
        record = journal._read_attempt(attempt)
        check(record["endpoints"] == {provider: sid} and record["copy_state"] == "verified"
              and record["state"] == "confirmed" and record["confirmation"] == record["receipt_id"]
              == record["reply_to"] == key and record["delivery"] == "receipt_verified")
        path, name, scope = verify(directory, key, record)
        check(project == Path(scope["project"]) and scope["recipient"] == provider)
        prefix = f"REPLY {key} "
        response = files.read_file(attempt, ["answer.txt"], 32768)[0].decode("utf8")
        check(record["started"] and len(record["started"]) == 1
              and record["started"][0]["provider"] == provider
              and journal.digest(response) == record["reply_hash"] and response.startswith(prefix)
              and 0 < len(response[len(prefix):].strip()) <= 4000)
        binding = json.loads(files.read_file(attempt, ["binding.json"], 131072)[0])
        check(binding["scope"] == scope and scope["recipient_pin"] ==
              bg.fingerprint([binding["record"], binding["project_key"]])
              and files.read_file(attempt, ["consumed"], 64)[0] == record["scope_hash"].encode())
        if provider == "claude":
            selection = Destination(SimpleNamespace(to="claude", title=scope["destination_title"], project=project))
            bg.verify_receipt(selection, scope, binding, record, scope["destination_title"])
        else:
            parent = scope["reply_to"]
            check(re.fullmatch("[0-9a-f]{24}", parent) and chats.canonical_id(record.get("queue_id")))
            _, _, original, prior = evidence(directory, parent, scope["caller_id"],
                                             Path(scope["caller_project"]), "claude")
            check(original["return_id"] == sid == prior["return_id"]
                  and prior["scope_hash"] == scope["parent_scope"])
            info, _ = bg.codex_identity(sid, project, binding["record"])
            stat_info = project.stat()
            check([stat_info.st_dev, stat_info.st_ino] == binding["project_key"])
            with Path(info["history"]).open("rb") as stream:
                prefix = stream.read(record["receipt_size"])
            check(len(prefix) == record["receipt_size"] > binding["record"]["size"]
                  and hashlib.sha256(prefix).hexdigest() == record["receipt_hash"])
            codex_proof(Path(info["history"]), binding["record"]["size"], record["receipt_size"],
                        record["started"][0]["prompt_hash"], record["reply_hash"])
        verify(directory, key, record)
        return path, name, scope, record
    except (OSError, ValueError, KeyError, TypeError, IndexError, journal.Halt):
        raise journal.Halt(INVALID) from None


def retrieve(directory, key, sid, log):
    try:
        attempt = folder(directory, "attempts", key)
        provider = "claude" if sid else "codex"
        if not sid:
            sid = chats.thread_hint()
        path, name, scope, record = evidence(directory, key, sid, Path.cwd().resolve(strict=True), provider)
        token = marker(record)
        receipt = attempt / "copy-retrieved"
        if receipt.exists():
            check(files.read_file(attempt, ["copy-retrieved"], 64)[0] == token)
        log("private_copy", id=key, path=str(path), name=name, untrusted=True, **scope["copy"])
        if not receipt.exists():
            write(receipt, token)
    except (OSError, ValueError, KeyError, TypeError, IndexError, journal.Halt):
        raise journal.Halt(INVALID) from None
