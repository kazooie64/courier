import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import courier as c


class Tests(unittest.TestCase):
    def setUp(self):
        self.target = str(uuid4())
        self.source = str(uuid4())
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        patches = [patch.object(Path, "home", return_value=self.home),
                   contextlib.redirect_stdout(io.StringIO())]
        for p in patches:
            p.__enter__()
            self.addCleanup(p.__exit__, None, None, None)
        self.dispatch = Mock()
        self.send = Mock()
        self.events = [
            dict(id=1, result={}),
            dict(id=2, result=dict(data=[])),
            dict(id=3, result=dict(thread=dict(id=self.target))),
            dict(method="turn/started", params=dict(threadId=self.target, turn=dict(id="t"))),
            dict(method="item/completed", params=dict(threadId=self.target, turnId="t",
                 item=dict(type="agentMessage", text="ACK test"))),
            dict(method="turn/completed", params=dict(threadId=self.target,
                 turn=dict(id="t", status="completed"))),
        ]

    def receive(self):
        return c.receive(self.send, iter(self.events).__next__, self.target, self.dispatch, "ACK test")

    def test_single_delivery(self):
        self.assertEqual(self.receive(), "ACK test")
        self.dispatch.assert_called_once()
        self.assertEqual([a.args[0] for a in self.send.call_args_list],
                         ["initialize", "initialized", "thread/loaded/list", "thread/resume"])
        self.assertEqual(self.send.call_args.args[1]["sandbox"], "read-only")

    def test_loaded(self):
        self.events[1]["result"]["data"].append(self.target)
        self.assertRaises(c.Stop, self.receive)
        self.dispatch.assert_not_called()

    def test_wrong_thread(self):
        self.events[2]["result"]["thread"]["id"] = self.source
        self.assertRaises(c.Stop, self.receive)
        self.dispatch.assert_called_once()

    def test_wrong_turn(self):
        self.events[4]["params"]["turnId"] = "other"
        self.assertRaises(c.Stop, self.receive)

    def test_wrong_reply(self):
        self.events[4]["params"]["item"]["text"] = "ACK stale"
        self.assertRaises(c.Stop, self.receive)

    def test_duplicate_reply(self):
        self.events.insert(4, self.events[4])
        self.assertRaises(c.Stop, self.receive)

    def test_failure_after_ack(self):
        self.events[-1]["params"]["turn"]["status"] = "failed"
        self.assertRaises(c.Stop, self.receive)

    def test_queue(self):
        path = self.home / ".codex" / "queue_1.sqlite"
        self.assertRaises(c.Stop, c.check_queue, self.target)
        self.assertFalse(path.exists())
        path.parent.mkdir()
        db = sqlite3.connect(path)
        self.addCleanup(db.close)
        db.execute("create table queued_items(thread_id text)")
        c.check_queue(self.target)
        db.execute("insert into queued_items values (?)", (self.target,))
        db.commit()
        with patch.object(c, "run") as run:
            self.assertRaises(c.Stop, c.enqueue, "cli", self.target, "message")
            run.assert_not_called()

    def test_busy_claude(self):
        with patch.object(c, "run") as run:
            run.return_value.stdout = json.dumps([dict(sessionId=self.source, status="busy")])
            self.assertRaises(c.Stop, c.ask, "cli", self.source, "ping", True)
            run.assert_called_once()

    def test_auth(self):
        with patch.object(c, "run") as run:
            run.return_value.stdout = '{"loggedIn":true,"authMethod":"api_key"}'
            self.assertRaises(c.Stop, c.check_auth, "cli", "cli")
        with patch.dict(c.os.environ, {"ANTHROPIC_API_KEY": "example", "OPENAI_API_KEY": "example"}):
            self.assertFalse({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"} & c.environment().keys())

    def test_failed_run_blocks_retry(self):
        args = ["courier.py", "--claude", self.source, "--codex", self.target, "--unloaded"]
        with patch.object(c.sys, "argv", args), patch.object(c, "probe", side_effect=c.Stop()) as probe:
            self.assertRaises(c.Stop, c.main)
            self.assertRaises(c.Stop, c.main)
            probe.assert_called_once()

    def test_full_route(self):
        marker = "AABBCCDDEEFF-12345678"
        with (patch.object(c, "binary", side_effect=str), patch.object(c, "check_auth"),
              patch.object(c, "check_queue"), patch.object(c.secrets, "token_hex", return_value=marker[:12]),
              patch.object(c, "ask", side_effect=["PING " + marker, "RECEIVED " + marker]) as ask,
              patch.object(c, "wake", return_value="ACK " + marker)):
            c.probe(self.source, self.target, False)
            self.assertEqual([call.args[1] for call in ask.call_args_list], [self.source] * 2)
            self.assertIn("ACK " + marker, ask.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
