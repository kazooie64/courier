"""Bound synchronous peer messages and return copies. No dispatch or retry logic here."""
import hashlib
import os
from pathlib import Path
import re

import async_delivery as bg
import chat_selection as chats
from chat_selection import ensure
from title_selection import Destination, plain
import verified_copy as copies


def configure(parser, args, seen):
    if not seen.intersection({"--peer", "--native-unavailable", "--via-courier", "--return-copy", "--current-claude"}):
        return False
    common = {"--current-claude", "--preview", "--send", "--binding", "--message", "--stdin"}
    if (not (args.preview ^ args.send) or (args.preview and args.binding is not None)
            or (args.send and not re.fullmatch("[0-9a-f]{64}", args.binding or ""))):
        parser.error("Preview first, then send with the binding")
    if args.peer:
        if (not (args.native_unavailable ^ args.via_courier) or not (args.title or "").strip()
                or seen - common - {"--peer", "--native-unavailable", "--via-courier", "--title", "--project"}
                or (args.peer == "codex" and args.current_claude is not None)):
            parser.error("Peer messaging requires an explicit route choice and exact title")
        args.to = args.origin = args.peer
    else:
        if (not re.fullmatch("[0-9a-f]{24}", args.return_copy or "") or not args.copy
                or seen - common - {"--return-copy", "--copy"}):
            parser.error("Use --return-copy TICKET --copy FILE")
        args.to, args.origin, args.reply_to = "codex", "claude", args.return_copy
        if args.message is None and not args.stdin:
            args.message = "Please acknowledge the returned copy manifest."
    args.direct = True
    return True


def claude_hint(explicit):
    hints = [x for x in (explicit, os.getenv("CLAUDE_SESSION_ID"), os.getenv("CLAUDE_CODE_SESSION_ID"))
             if x is not None]
    ensure(len(set(hints)) == 1 and chats.canonical_id(hints[0]),
           "Missing or conflicting Claude host session context")
    return hints[0]


class Original(Destination):
    """Resolve by the parent's pinned Codex identity, never by a display title."""
    def __init__(self, args, info, snapshot):
        self.info, self.snapshot = info, snapshot
        super().__init__(args)

    def lookup(self):
        project = chats.project_path(self.info["project"])
        info, record = bg.codex_identity(self.info["id"], project, getattr(self, "record", self.snapshot))
        ensure(info["history"] == self.info["history"], "Original history moved")
        return project, Path(info["history"]), record


class Route:
    def __init__(self, directory, args):
        self.directory, self.args = directory, args
        self.project = chats.project_path(Path.cwd())
        self.caller, self.record = self.identify()
        if args.peer:
            self.target = Destination(args)
            ensure(self.target.session != self.caller, "Refusing a self-send")
        else:
            self.parent, info, snapshot = self.original()
            args.title = info["name"]
            self.target = Original(args, info, snapshot)

    def identify(self):
        if self.args.origin == "codex":
            info, record = bg.origin(self.project, getattr(self, "record", None))
            return info["id"], record
        sid = claude_hint(self.args.current_claude)
        path = plain(chats.folder(self.project) / (sid + ".jsonl"))
        record = chats.metadata(path, self.project, named=True)
        if hasattr(self, "record"):
            with path.open("rb") as stream:
                ensure(hashlib.sha256(stream.read(self.record["size"])).hexdigest()
                       == self.record["fingerprint"], "Claude caller history changed")
        return sid, record

    def original(self):
        key = self.args.return_copy
        _, _, scope, record = copies.evidence(self.directory, key, self.caller, self.project, "claude")
        sid = scope["return_id"]
        ensure(scope.get("async_delivery") and record["return_id"] == sid
               and scope["sender_provider"] == "codex", "Not an original Codex copy")
        project = chats.project_path(record["origin_project"])
        snapshot = record["origin_snapshot"]
        info, _ = bg.codex_identity(sid, project, snapshot)
        ensure(bg.origin_pin(info, snapshot) == scope["origin_pin"], "Original Codex evidence changed")
        return record["scope_hash"], info, snapshot

    def recheck(self):
        sid, record = self.identify()
        ensure(sid == self.caller and record["identity"] == self.record["identity"]
               and record.get("relocation") == self.record.get("relocation"),
               "Caller changed")
        if not self.args.peer:
            ensure(self.original()[0] == self.parent, "Parent copy changed")

    def bind(self, scope):
        dest = self.target
        scope.update(sender_provider=self.args.origin, caller_id=self.caller,
                     caller_project=str(self.project), caller_identity=list(self.record["identity"]),
                     peer=bool(self.args.peer), via_courier=self.args.via_courier)
        scope["request_id"] = bg.fingerprint(["local", self.caller, self.args.peer, scope["request_id"]])[:24]
        scope.update(destination_title=self.args.title,
                     recipient_pin=bg.fingerprint([dest.record, dest.project_key]))
        if not self.args.peer:
            scope.update(parent_scope=self.parent)
        return bg.fingerprint([scope, bool(self.args.project)])


def check_claude_receipt(attempt):
    target = attempt.selection
    project, path, current = target.lookup()
    st = project.stat()
    ensure(project == target.project and path == target.path and current["session"] == target.session
           and target.project_key == (st.st_dev, st.st_ino)
           and current.get("relocation") == target.record.get("relocation")
           and current.get("ownership") == target.record.get("ownership")
           and current["identity"] == target.record["identity"], "Changed Claude recipient")
    with path.open("rb") as stream:
        ensure(hashlib.sha256(stream.read(attempt.data["receipt_size"])).hexdigest()
               == attempt.data["receipt_hash"], "Changed Claude receipt")
