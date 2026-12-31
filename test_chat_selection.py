"""Offline direct selection contracts, with synthetic provider profiles only."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import chat_selection as select
import courier as c
from dispatch_attempt import Halt, inspect


class Direct(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = self.home / "Game Dev"
        self.project.mkdir()
        self.enterContext(contextlib.chdir(self.home))
        for key, value in dict(HOME=str(self.home), USERPROFILE=str(self.home),
                               CODEX_THREAD_ID=str(uuid4()), CODEX_HOME=None, CLAUDE_CONFIG_DIR=None).items():
            if key in os.environ:
                self.addCleanup(os.environ.__setitem__, key, os.environ[key])
            else:
                self.addCleanup(os.environ.pop, key, None)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.dest = str(uuid4())
        self.key = uuid4().hex[:24]
        self.selector = ["--claude", self.dest]
        self.mode = "success"
        self.kind = "message"
        self.history = self.fixture(self.project, self.dest)
        self.enterContext(patch.object(c, "binary", side_effect=lambda n: n))
        self.auth = self.enterContext(patch.object(c, "check_auth"))
        self.state = self.enterContext(patch.object(c, "claude_state", return_value="unloaded"))
        self.server = self.enterContext(patch.object(c, "app_server", side_effect=self.read))
        self.cli = self.enterContext(patch.object(c, "run", side_effect=self.send))
        self.enterContext(patch.object(c, "codex_state", side_effect=AssertionError))
        self.enterContext(patch.object(c, "check_queue", side_effect=AssertionError))

    def row(self, project, session, content):
        return dict(type="user", sessionId=session, cwd=str(project),
                    message=dict(role="user", content=content))

    def fixture(self, project, session):
        folder = select.folder(project)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (session + ".jsonl")
        path.write_text(json.dumps(self.row(project, session, "private history")) + "\n"
                        + json.dumps(dict(type="custom-title", sessionId=session,
                                          customTitle="Game Desk")) + "\n")
        return path

    def read(self, cli, operation):
        thread = dict(id=os.environ["CODEX_THREAD_ID"], cwd=str(self.home))
        events = iter([dict(id=1, result={}), dict(id=2, result=dict(thread=thread))])
        send = Mock()
        result = operation(send, events.__next__)
        send.assert_called_with("thread/read", dict(threadId=thread["id"], includeTurns=False), 2)
        return result

    def send(self, cli, flag, session, *args):
        self.assertEqual(session, self.dest)
        self.assertEqual(Path.cwd(), self.project)
        self.assertEqual(flag, "--session-id" if self.selector[0] == "--new-claude" else "--resume")
        prompt = args[-1]
        self.assertNotIn(os.environ["CODEX_THREAD_ID"], prompt)
        packet = json.loads(prompt.splitlines()[-1])
        self.assertEqual(packet["sender"], "invoking caller")
        self.assertEqual(packet["sender_provider"], "codex")
        self.assertEqual((packet["id"], packet["kind"]), (self.key, self.kind))
        if self.mode == "interrupt":
            raise KeyboardInterrupt
        if self.mode not in ("absent", "queued"):
            row = self.row(self.project, session, prompt)
            if self.mode == "wrong":
                row["sessionId"] = str(uuid4())
            if self.mode == "changed":
                row["message"]["content"] += "extra"
            with self.history.open("a") as out:
                out.write((json.dumps(row) + "\n") * (2 if self.mode == "batch" else 1))
        link = "bad" if self.mode == "unlinked" else self.key
        return Mock(stdout=json.dumps(dict(session_id=session,
                                           subtype="queued" if self.mode == "queued" else "success",
                                           result=f"REPLY {link} answer")))

    def invoke(self, *args):
        output = io.StringIO()
        with (patch.object(sys, "argv", ["courier.py", "--project", str(self.project), *args]),
              contextlib.redirect_stdout(output), contextlib.chdir(self.home)):
            c.main()
        self.assertNotIn("private history", output.getvalue())
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def execute(self, binding=None):
        flags = ["--preview"] if binding is None else ["--send", "--binding", binding]
        return self.invoke("--from", "codex", "--direct", "--current-codex", "--request-id",
                           self.key, "--kind", self.kind, "--message", "hello", *self.selector, *flags)

    def preview(self):
        return self.execute()[0]["binding"]

    def status(self):
        return inspect(self.home / ".courier", self.key)

    def test_five_app_only_callers(self):
        for i in range(5):
            os.environ["CODEX_THREAD_ID"] = str(uuid4())
            self.key = uuid4().hex[:24]
            self.kind = "work-order" if i % 2 else "message"
            result = self.execute(self.preview())
            self.assertEqual(result[0]["endpoints"], {"claude": self.dest})
            self.assertEqual(result[0]["sender"], "invoking caller")
            self.assertEqual(result[0]["sender_provider"], "codex")
            self.assertEqual(result[-2]["reply_to"], self.key)
            self.assertEqual(result[-2]["body"], "answer")
            self.assertEqual(self.status()["receipt_id"], self.key)
            self.assertEqual(self.status()["state"], "confirmed")
            with self.assertRaises(c.Stop):
                self.execute("repeat")
        self.assertEqual(self.cli.call_count, 5)
        self.assertFalse((self.home / ".codex").exists())

    def test_discover_refresh_and_collision(self):
        self.history.unlink()
        self.assertFalse(self.invoke("--list-claude")[0]["chats"])
        self.fixture(self.project, self.dest)
        other = self.home / "Other"
        other.mkdir()
        self.fixture(other, str(uuid4()))
        self.assertEqual(self.invoke("--list-claude")[0]["chats"],
                         [dict(session=self.dest, title="Game Desk")])
        self.selector = ["--claude-title", "game desk"]
        binding = self.preview()
        self.fixture(self.project, str(uuid4()))
        with self.assertRaises(Halt):
            self.execute(binding)
        self.selector = ["--claude", self.dest]
        self.preview()
        self.auth.assert_not_called()
        self.cli.assert_not_called()
        self.assertFalse((self.home / ".courier").exists())

    def test_new_only_when_unused(self):
        self.selector = ["--new-claude", self.dest]
        with self.assertRaises(Halt):
            self.preview()
        self.history.unlink()
        self.execute(self.preview())
        self.assertEqual(self.status()["state"], "confirmed")

    def test_identity_and_drift(self):
        binding = self.preview()
        self.history.write_text(self.history.read_text() + "\n")
        with self.assertRaises(c.Stop):
            self.execute(binding)
        self.history.write_text(json.dumps(self.row(self.home, self.dest, "wrong")) + "\n")
        with self.assertRaises(Halt):
            self.preview()
        self.history.unlink()
        with self.assertRaises(Halt):
            self.preview()
        self.cli.assert_not_called()

    def test_unverified_caller(self):
        binding = self.preview()
        self.server.side_effect = None
        self.server.return_value = dict(id=str(uuid4()), cwd=str(self.home))
        with self.assertRaises(Halt):
            self.execute(binding)
        self.assertEqual(self.status()["state"], "not_sent")
        self.cli.assert_not_called()
        self.key = uuid4().hex[:24]
        del os.environ["CODEX_THREAD_ID"]
        with self.assertRaises(Halt):
            self.preview()

    def test_busy_and_denied(self):
        self.state.return_value = "busy"
        with self.assertRaises(c.Stop):
            self.execute(self.preview())
        self.key = uuid4().hex[:24]
        self.auth.side_effect = c.Stop("denied")
        with self.assertRaises(c.Stop):
            self.execute(self.preview())
        self.cli.assert_not_called()

    def check_failure(self, mode, evidence=None):
        self.mode = mode
        binding = self.preview()
        with self.assertRaises((c.Stop, Halt, KeyboardInterrupt)):
            self.execute(binding)
        self.assertEqual(self.status()["state"], "uncertain")
        self.assertEqual(self.status().get("delivery"), evidence)
        self.assertNotIn("confirmation", self.status())
        with self.assertRaises(c.Stop):
            self.execute(binding)
        self.cli.assert_called_once()

    def test_queue(self):
        self.check_failure("queued", "queued")

    def test_interrupt(self):
        self.check_failure("interrupt")

    def test_receipt_only(self):
        self.check_failure("unlinked", "receipt_verified")

    def test_missing_receipt(self):
        self.check_failure("absent")

    def test_wrong_receiver(self):
        self.check_failure("wrong")

    def test_wrong_payload(self):
        self.check_failure("changed")

    def test_multiple_inputs(self):
        self.check_failure("batch")

    def test_scope_changes(self):
        binding = self.preview()
        self.kind = "work-order"
        with self.assertRaises(c.Stop):
            self.execute(binding)
        self.kind = "message"
        os.environ["CODEX_THREAD_ID"] = str(uuid4())
        with self.assertRaises(c.Stop):
            self.execute(binding)
        self.cli.assert_not_called()

    def test_no_app_access(self):
        self.server.side_effect = lambda cli, op: op(Mock(), lambda: dict(id=1, error={}))
        with self.assertRaises(Halt):
            self.execute(self.preview())
        self.assertEqual(self.status()["state"], "not_sent")
        self.cli.assert_not_called()

    def test_changed_during_preflight(self):
        binding = self.preview()
        self.auth.side_effect = lambda *_: self.history.unlink()
        with self.assertRaises(Halt):
            self.execute(binding)
        self.assertEqual(self.status()["state"], "not_sent")
        self.cli.assert_not_called()

    def test_nondefault_profile(self):
        with patch.object(select, "private_root", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.preview()
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / "other")
        with self.assertRaises(Halt):
            self.preview()
        self.cli.assert_not_called()

    def test_other_readable_hint_is_never_an_endpoint(self):
        hint = str(uuid4())
        os.environ["CODEX_THREAD_ID"] = hint
        root = self.home / ".courier"
        prior = root / "attempts" / uuid4().hex[:24]
        prior.mkdir(parents=True)
        (prior / "status.json").write_text(json.dumps(dict(
            state="uncertain", endpoints=dict(claude=str(uuid4()), codex=hint))))
        lock = root / (hint + ".lock")
        lock.write_text("other owner")
        preview = self.execute()[0]
        result = self.execute(preview["binding"])
        journal = json.loads((root / "attempts" / self.key / "status.json").read_text())
        self.assertNotIn(hint, json.dumps([preview, result, journal, self.status()]))
        self.assertEqual(journal["endpoints"], {"claude": self.dest})
        self.assertEqual(self.status()["sender"], "invoking caller")
        self.assertEqual(self.status()["sender_provider"], "codex")
        self.assertEqual(self.status()["reply_destination"], "caller stdout")
        self.assertEqual(result[-2]["body"], "answer")
        self.assertEqual(lock.read_text(), "other owner")

    def test_uncertain_holds_only_receiver_and_allows_unrelated_pair(self):
        self.check_failure("interrupt")
        root = self.home / ".courier"
        hint = os.environ["CODEX_THREAD_ID"]
        self.assertEqual([p.stem for p in root.glob("*.lock")], [self.dest])
        pair = dict(claude=str(uuid4()), codex=hint)
        c.dispatch_attempt.Attempt(root, dict(endpoints=pair), lambda: None).claim()
        pair["claude"] = self.dest
        with self.assertRaisesRegex(Halt, "Unresolved prior"):
            c.dispatch_attempt.Attempt(root, dict(endpoints=pair), lambda: None).claim()

    def test_existing_recipient_lock_stops_send(self):
        root = self.home / ".courier"
        root.mkdir()
        lock = root / (self.dest + ".lock")
        lock.write_text("other owner")
        with self.assertRaisesRegex(c.Stop, "Session locked"):
            self.execute(self.preview())
        self.assertEqual(lock.read_text(), "other owner")
        self.cli.assert_not_called()

    def test_directory_change_and_return(self):
        away = self.row(self.home, self.dest, "away")
        back = self.row(self.project, self.dest, "back")
        with self.history.open("a") as out:
            out.write(json.dumps(away) + "\n")
        with self.assertRaises(Halt):
            self.preview()
        with self.history.open("a") as out:
            out.write(json.dumps(back) + "\n")
        self.execute(self.preview())
        self.assertEqual(self.status()["state"], "confirmed")

    def test_wrong_origin_or_mixed_session(self):
        back = self.row(self.project, self.dest, "back")
        for rows in ([self.row(self.home, self.dest, "away"), back],
                     [back, self.row(self.project, str(uuid4()), "other"), back],
                     [back, dict(back, isSidechain=True), back],
                     [back, dict(back, cwd="relative"), back]):
            self.history.write_text("".join(json.dumps(x) + "\n" for x in rows))
            with self.assertRaises(Halt):
                self.preview()
        self.cli.assert_not_called()
