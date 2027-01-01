"""Track a single Courier dispatch and its linked reply across interruptions."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import secrets
import re
import time
from uuid import uuid4


class Halt(Exception):
    pass


TTL = 120


def digest(value):
    return hashlib.sha256(value.encode("utf8")).hexdigest()


def now():
    return dt.datetime.now(dt.timezone.utc)


def scope(args, body, project, route_hash, job):
    sender = args.origin or "claude"
    recipient = "codex" if sender == "claude" else "claude"
    sequence = [recipient] if args.direct else [sender, recipient, sender]
    endpoints = dict(claude=str(args.claude))
    attribution = dict(sender=sender)
    if getattr(args, "current_codex", False):
        attribution = dict(sender="invoking caller", sender_provider="codex")
    else:
        endpoints["codex"] = str(args.codex)
    return dict(route=args.route, project=str(project), **attribution, recipient=recipient,
                mode="probe" if args.probe else "direct" if args.direct else "full",
                endpoints=endpoints,
                turns={p: sequence.count(p) for p in ("codex", "claude")},
                reply_destination="caller stdout" if args.direct else sender,
                kind="synthetic probe" if args.probe else args.kind,
                payload_sha256=digest(body if not args.probe else "Courier synthetic random ping v1"),
                expiry_seconds=TTL, reply_to=args.reply_to,
                order=str(args.execute) if args.execute else None, format=args.format,
                requirements_sha256=digest(json.dumps(args.require)),
                route_sha256=route_hash,
                code=dict(repo=str(job.repo), target=args.target,
                          cases_sha256=digest(json.dumps(job.cases))) if job else None)


def _read_attempt(path):
    try:
        for retry in range(6):
            try:
                return json.loads((path / "status.json").read_text(encoding="utf8"))
            except PermissionError:
                if retry == 5:
                    raise
                time.sleep(0.02 * (retry + 1))
    except FileNotFoundError:
        # Initialization may stop before the first atomic status write.
        # A launch always requires the durable claim marker. Only an
        # existing, unclaimed directory can safely be treated as unsent.
        if not path.is_dir():
            raise
        try:
            (path / "consumed").lstat()
        except FileNotFoundError:
            return dict(id=path.name, state="not_sent", initialization_incomplete=True, started=[])
        raise Halt("Claimed attempt has no status. Inspect before sending") from None


def inspect(directory, key):
    data = _read_attempt(directory / "attempts" / key)
    if "return_id" in data:
        data["retrieved"] = (directory / "attempts" / key / "retrieved").is_file()
    result = {k: data[k] for k in ("peer", "denied", "copy", "copy_state", "worker", "worker_error", "return_id", "return_state",
                                "return_queue_id", "retrieved", "id", "state", "updated_at", "scope_hash", "expires",
                                "claimed_at", "stopped_before_launch", "started", "reply_to", "reply_hash",
                                "sender", "sender_provider", "reply_destination",
                                "confirmation", "delivery", "queue_id", "receipt_id", "initialization_incomplete") if k in data}
    if "copy" in result:
        import verified_copy
        verified_copy.status(directory, key, result)
    return result


class Attempt:
    def __init__(self, directory, summary, recheck):
        self.root = directory / "attempts"
        self.summary = summary
        self.recheck = recheck
        self.id = summary.get("request_id", secrets.token_hex(12))
        if not re.fullmatch("[0-9a-f]{24}", self.id):
            raise Halt("Invalid request ID")
        self.path = self.root / self.id
        self.path.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.key = digest(json.dumps(summary, sort_keys=True))
        self.deadline = time.monotonic() + TTL
        self.expires = now() + dt.timedelta(seconds=TTL)
        self.data = dict(id=self.id, scope_hash=self.key, expires=self.expires.isoformat(),
                         started=[], endpoints=summary["endpoints"])
        if summary.get("peer"):
            self.data["peer"] = True
        if "sender_provider" in summary:
            self.data.update(sender=summary["sender"], sender_provider=summary["sender_provider"],
                             reply_destination=summary["reply_destination"])
        self.update("not_sent")

    def update(self, state, **fields):
        data = dict(self.data, state=state, updated_at=now().isoformat(), **fields)
        temp = self.path / (uuid4().hex + ".tmp")
        with temp.open("x", encoding="utf8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        # Windows readers can briefly prevent replacing the journal. Retry only
        # this atomic local rename, never the associated provider operation.
        for retry in range(6):
            try:
                temp.replace(self.path / "status.json")
                break
            except PermissionError:
                if retry == 5:
                    raise
                time.sleep(0.02 * (retry + 1))
        self.data = data

    def check(self):
        self.recheck()
        # Scope checks can block on the filesystem. Read both clocks last.
        if (self.key != digest(json.dumps(self.summary, sort_keys=True))
                or now() >= self.expires or time.monotonic() >= self.deadline):
            raise Halt("Expired or changed scope")

    def claim(self):
        self.check()
        for other in self.root.iterdir():
            if other == self.path or not other.is_dir():
                continue
            prior = _read_attempt(other)
            if prior["state"] in ("not_sent", "confirmed"):
                continue
            # Direct callers have only a Claude endpoint. Older paired records retain both.
            endpoints = prior["endpoints"]
            provider = prior.get("sender_provider")
            expected = {provider} if prior.get("peer") else {"claude", "codex"} - {provider}
            if set(endpoints) != expected or not all(endpoints.values()):
                raise Halt("Incomplete prior attempt. Inspect before sending")
            if any(endpoints.get(k) == value for k, value in self.data["endpoints"].items()):
                raise Halt("Unresolved prior attempt. Inspect before sending")
        if (self.path / "consumed").exists():
            raise Halt("Attempt already claimed")
        self.check()
        with (self.path / "consumed").open("x", encoding="ascii") as f:
            f.write(self.key)
            f.flush()
            os.fsync(f.fileno())
        self.update("not_sent", claimed_at=now().isoformat())

    def start(self, provider, endpoint, prompt):
        self.check()
        started = self.data["started"]
        order = [self.summary["recipient"]]
        if self.summary["mode"] != "direct":
            order = [self.summary["sender"], *order, self.summary["sender"]]
        if (len(started) >= len(order) or provider != order[len(started)]
                or not self.data.get("claimed_at") or self.data["state"] == "confirmed"
                or "stopped_before_launch" in self.data
                or str(endpoint) != self.summary["endpoints"][provider]
                or sum(t["provider"] == provider for t in started) >= self.summary["turns"][provider]):
            raise Halt("Turn outside requested scope")
        self.update("uncertain", started=started + [dict(provider=provider, prompt_hash=digest(prompt))])

    def before_launch(self, provider, endpoint, prompt):
        previous = self.data["started"]
        self.start(provider, endpoint, prompt)
        # A crash after the durable intent must still look uncertain. Only a
        # known stop here proves that this particular launch never happened.
        try:
            self.check()
        except BaseException:
            self.update("uncertain" if previous else "not_sent", started=previous,
                        stopped_before_launch=provider)
            raise

    def reply(self, link, value):
        if link != self.id or self.data.get("reply_to"):
            raise Halt("Invalid reply link")
        self.update("uncertain", reply_to=link, reply_hash=digest(value))

    def finish(self):
        if len(self.data["started"]) != sum(self.summary["turns"].values()):
            raise Halt("Incomplete requested turn sequence")
        if self.data.get("reply_to") != self.id or self.data["state"] != "uncertain":
            raise Halt("Missing linked reply")
        self.update("confirmed", confirmation=self.id)
