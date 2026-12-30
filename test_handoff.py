import argparse
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch

import handoff as h


class Handoffs(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp).resolve()
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(h, "HOME", self.root))
        self.enterContext(contextlib.chdir(self.root))
        self.a, self.b = [
            dict(name="Team", provider=x, aliases=[x + ".team", x],
                 id=str(uuid.uuid4()), project=tmp, outbox=tmp + "/out",
                 inbox=tmp + "/in", references=tmp + "/shared")
            for x in ("codex", "claude")]
        self.key = str(uuid.uuid4())
        self.path = self.root / "transfers" / self.key
        for name in ("out", "in", "shared/ref"):
            (self.root / name).mkdir(parents=True)
        self.file = self.root / "out/test.ps1"
        self.file.write_bytes(bytes(range(256)) * 256)
        self.witness = self.root / "shared/ref/check.txt"
        self.witness.write_bytes(b"marker")
        self.args = argparse.Namespace(id=self.key, action="send", sender="codex",
            recipient="claude", message="hello", file=["test.ps1"], folder="ref",
            witness="check.txt", defer=False)
        self.enterContext(patch.object(h, "directory", return_value=[self.a, self.b]))
        self.identity = self.enterContext(patch.object(h, "identity", return_value=self.file))
        for name in ("binary", "check_auth", "check_queue"):
            self.enterContext(patch.object(h.c, name))
        self.busy = self.enterContext(patch.object(h.c, "claude_state", return_value="idle"))
        self.ask = self.enterContext(patch.object(h.c, "ask",
            side_effect=lambda *a: a[2].split("Reply exactly ")[1].split("\n")[0]))
        self.run = self.enterContext(patch.object(h.subprocess, "run", side_effect=self.verifier))

    def verifier(self, *a, **kw):
        data = h.read(self.path)["manifest"]["files"]
        try:
            hashes = h.verify(self.b, self.key, data)
        except h.Mismatch:
            return argparse.Namespace(returncode=3)
        return argparse.Namespace(returncode=0, stdout=json.dumps(hashes))

    def test_ambiguous_missing_and_alias(self):
        self.assertRaisesRegex(ValueError, "Ambiguous", h.lookup, "Team", h.directory())
        self.assertRaisesRegex(ValueError, "Missing", h.lookup, "unknown", h.directory())
        self.assertEqual(h.lookup("CODEX", h.directory()), self.a)
        self.identity.side_effect = FileNotFoundError
        self.assertRaises(FileNotFoundError, h.transfer, self.args)
        self.ask.assert_not_called()

    def test_colliding_canonical_alias(self):
        self.a["aliases"][0] = self.b["aliases"][0]
        self.assertRaisesRegex(ValueError, "Ambiguous", h.transfer, self.args)
        self.ask.assert_not_called()

    def test_duplicate_and_reference(self):
        h.transfer(self.args)
        h.transfer(self.args)
        self.ask.assert_called_once()
        self.assertEqual(h.read(self.path)["phase"], "confirmed")
        folder = h.target_dir(self.b, self.key)
        self.assertEqual(list(folder.iterdir()), [folder / "file-0.blob"])
        self.assertEqual((folder / "file-0.blob").read_bytes(), self.file.read_bytes())
        self.args.message = "different"
        self.assertRaisesRegex(ValueError, "Duplicate ID", h.transfer, self.args)
        self.args.action = "resume"
        self.witness.write_bytes(b"altered")
        self.assertRaises(h.Mismatch, h.transfer, self.args)

    def test_busy_and_restart(self):
        self.busy.return_value = "busy"
        h.transfer(self.args)
        self.ask.assert_not_called()
        self.assertEqual(h.read(self.path)["phase"], "pending")
        self.busy.return_value = "unloaded"
        self.args.action = "resume"
        h.transfer(self.args)
        self.assertEqual(h.read(self.path)["phase"], "confirmed")
        self.ask.assert_called_once()

    def test_uncertain_recovery(self):
        def crash(*args):
            self.file.write_bytes(self.file.read_bytes() + (
                json.dumps(dict(message=dict(role="user", content=args[2]))) + "\n" +
                json.dumps(dict(message=dict(role="assistant",
                    content=args[2].split("Reply exactly ")[1].split("\n")[0]))) + "\n").encode())
            raise TimeoutError()
        self.ask.side_effect = crash
        self.assertRaises(TimeoutError, h.transfer, self.args)
        self.assertTrue(h.read(self.path)["uncertain"])
        self.assertEqual(len(list(self.root.glob("*.lock"))), 2)
        self.args.action = "resume"
        h.transfer(self.args)
        self.ask.assert_called_once()
        self.assertFalse(list(self.root.glob("*.lock")))

    def test_no_resend_on_ambiguous_timeout(self):
        self.ask.side_effect = TimeoutError()
        self.assertRaises(TimeoutError, h.transfer, self.args)
        self.args.action = "resume"
        self.assertRaisesRegex(ValueError, "Uncertain", h.transfer, self.args)
        self.ask.assert_called_once()
        self.args.action, self.args.reconciled = "abandon", True
        h.transfer(self.args)
        self.assertEqual(h.read(self.path)["phase"], "abandoned")
        self.assertFalse(list(self.root.glob("*.lock")))

    def test_tamper(self):
        self.busy.return_value = "busy"
        h.transfer(self.args)
        (h.target_dir(self.b, self.key) / "file-0.blob").write_bytes(b"bad")
        self.busy.return_value = "idle"
        self.args.action = "resume"
        self.assertRaises(h.Mismatch, h.transfer, self.args)
        self.assertEqual(h.read(self.path)["phase"], "failed")
        self.args.action = "send"
        self.assertRaises(ValueError, h.transfer, self.args)

    def test_verifier_restart(self):
        self.run.side_effect = [argparse.Namespace(returncode=1)]
        self.assertRaisesRegex(ValueError, "Verifier unavailable", h.transfer, self.args)
        self.assertEqual(h.read(self.path)["phase"], "received")
        self.run.side_effect = self.verifier
        self.args.action = "resume"
        h.transfer(self.args)
        self.assertEqual(h.read(self.path)["phase"], "confirmed")
        self.ask.assert_called_once()

    def test_reject_escape_and_overwrite(self):
        for name in ("../test", "a/../b", r"C:\test", "/test", "test.ps1:stream", "nul"):
            with self.assertRaises((ValueError, OSError)):
                h.safe(self.a["outbox"], name)
        self.assertRaises(FileNotFoundError, h.safe, self.a["outbox"], "none")
        (self.root / "out/link").hardlink_to(self.file)
        self.assertRaises(ValueError, h.safe, self.a["outbox"], "link")
        (self.root / "out/link").unlink()
        folder = self.root / "in" / self.key
        folder.mkdir()
        (folder / "file-0.blob").write_text("private")
        self.assertRaises(FileExistsError, h.transfer, self.args)
        self.assertEqual((folder / "file-0.blob").read_text(), "private")

    def test_concurrency(self):
        with h.exclusive(self.root):
            with self.assertRaises(sqlite3.OperationalError), h.exclusive(self.root):
                self.fail()
        with h.sessions(self.a, self.b, self.key):
            with self.assertRaises(ValueError), h.sessions(self.a, self.b, "another"):
                self.fail()

    def test_deferred_receipt(self):
        self.args.sender, self.args.recipient = "claude", "codex"
        self.args.defer = True
        with patch.object(h.c, "codex_state", return_value=("loaded", self.file)), \
                patch.object(h.c, "enqueue") as queue:
            h.transfer(self.args)
            self.assertEqual(h.read(self.path)["phase"], "queued")
            self.args.action = "resume"
            self.assertRaisesRegex(ValueError, "Waiting", h.transfer, self.args)
            with self.file.open("ab") as f:
                for entry in [
                    dict(type="event_msg", payload=dict(type="task_started",
                         turn_attribution=dict(turn_trigger="queue"))),
                    dict(type="response_item", payload=dict(role="user",
                         content=[dict(type="input_text", text=queue.call_args.args[2])]))]:
                    f.write(json.dumps(entry).encode() + b"\n")
            h.transfer(self.args)
            queue.assert_called_once()
            self.assertEqual(h.read(self.path)["phase"], "confirmed")
            self.assertEqual(self.ask.call_count, 2)
