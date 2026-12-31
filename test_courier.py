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
        args = ["courier.py", "--claude", self.source, "--codex", self.target, "--send", "--probe"]
        def uncertain(*_):
            c.delivery_started = True
            raise c.Stop()

        with patch.object(c.sys, "argv", args), patch.object(c, "probe", side_effect=uncertain) as probe:
            self.assertRaises(c.Stop, c.main)
            self.assertRaises(c.Stop, c.main)
            probe.assert_called_once()

    def test_full_route(self):
        marker = "AABBCCDDEEFF-12345678"
        with (patch.object(c, "binary", side_effect=str), patch.object(c, "check_auth"),
              patch.object(c, "check_queue"), patch.object(c, "attempt_id", return_value=marker[:12]),
              patch.object(c, "ask", side_effect=["PING " + marker, "RECEIVED " + marker]) as ask,
              patch.object(c, "codex_turn", return_value="ACK " + marker)):
            c.probe(self.source, self.target, False)
            self.assertEqual([call.args[1] for call in ask.call_args_list], [self.source] * 2)
            self.assertIn("ACK " + marker, ask.call_args.args[2])

    def test_cold_and_loaded(self):
        path = self.home / "history"
        path.touch()
        for state in ("loaded", "unloaded"):
            with (patch.object(c, "codex_state", return_value=(state, path)),
                  patch.object(c, "enqueue") as enqueue,
                  patch.object(c, "wait_history", return_value="sent"),
                  patch.object(c, "wake", side_effect=lambda cli, t, send, check: send() or "sent") as wake):
                enqueue.return_value = None
                self.assertEqual(c.codex_turn("cli", self.target, "hello", lambda a: a == "sent"), "sent")
                enqueue.assert_called_once()
                self.assertEqual(wake.call_count, int(state == "unloaded"))

    def test_state_changed(self):
        path = self.home / "history"
        path.touch()
        with (patch.object(c, "codex_state", side_effect=[("loaded", path), ("unloaded", path)]),
              patch.object(c, "enqueue") as send):
            self.assertRaises(c.Stop, c.codex_turn, "cli", self.target, "hello", bool)
            send.assert_not_called()

    def test_lock_file(self):
        path = self.home / "test.lock"
        self.assertEqual(c.writer_state(path), "unloaded")
        path.touch()
        self.assertRaises(c.Stop, c.writer_state, path)
        with patch.object(Path, "open", side_effect=PermissionError):
            self.assertEqual(c.writer_state(path), "loaded")

    def test_history_correlation(self):
        path = self.home / "history"
        for trigger, body, turn, ok in [("queue", "question", "a", True), ("user", "question", "a", False),
                                        ("queue", "stale", "a", False), ("queue", "question", "b", False)]:
            events = [
                dict(type="event_msg", payload=dict(type="task_started", turn_id="a",
                     turn_attribution=dict(turn_trigger=trigger))),
                dict(type="response_item", payload=dict(type="message", role="user",
                     content=[dict(type="input_text", text=body)])),
                dict(type="event_msg", payload=dict(type="task_complete", turn_id=turn,
                     last_agent_message="answer"))]
            path.write_text("".join(json.dumps(x) + "\n" for x in events))
            if ok:
                self.assertEqual(c.wait_history(path, 0, "question", 1), "answer")
            else:
                self.assertRaises(c.Stop, c.wait_history, path, 0, "question", 0.1)

    def test_both_directions(self):
        mid = "f" * 24
        for sender in ("claude", "codex"):
            other = "codex" if sender == "claude" else "claude"
            for direct in (True, False):
                with self.subTest(sender=sender, direct=direct), contextlib.ExitStack() as stack:
                    for name in ("check_auth", "check_queue", "codex_state", "binary"):
                        stack.enter_context(patch.object(c, name))
                    stack.enter_context(patch.object(c, "claude_state", return_value="idle"))
                    stack.enter_context(patch.object(c, "attempt_id", return_value=mid))
                    calls = []
                    replies = iter((["SEND " + mid] if not direct else []) +
                                   ["REPLY " + mid + " outlined"] + (["RECEIVED " + mid] if not direct else []))

                    def respond(_cli, session, prompt, check):
                        calls.append(("claude" if session == self.source else "codex", prompt))
                        reply = next(replies)
                        if callable(check):
                            self.assertTrue(check(reply))
                            self.assertFalse(check("REPLY bad stale"))
                        return reply

                    for name in ("ask", "codex_turn"):
                        stack.enter_context(patch.object(c, name, side_effect=respond))
                    text = 'Review the "plan"\nΔ'
                    c.exchange(self.source, self.target, sender, "work-order", text, "0"*24, direct)
                    self.assertEqual([i for i, _ in calls], [other] if direct else [sender, other, sender])
                    data = json.loads(calls[int(not direct)][1].split("\n", 1)[1])
                    self.assertEqual((data["body"], data["reply_to"], data["kind"]), (text, "0"*24, "work-order"))
                    if not direct:
                        self.assertIn("outlined", calls[-1][1])

    def test_preflight_unlocks(self):
        args = ["courier.py", "--claude", self.source, "--codex", self.target, "--send", "--from", "codex",
                "--direct", "--message", "hello"]
        with patch.object(c.sys, "argv", args), patch.object(c, "exchange", side_effect=c.Stop()):
            self.assertRaises(c.Stop, c.main)
            self.assertFalse(list((self.home / ".courier").glob("*.lock")))

    def test_status_never_sends(self):
        args = ["courier.py", "--claude", self.source, "--codex", self.target, "--status"]
        with (patch.object(c.sys, "argv", args), patch.object(c, "binary"),
              patch.object(c, "claude_state", return_value="idle"),
              patch.object(c, "codex_state", return_value=("loaded", None)),
              patch.object(c, "probe") as probe, patch.object(c, "exchange") as send):
            c.main()
            probe.assert_not_called()
            send.assert_not_called()

    def test_busy_before_dispatch(self):
        with (patch.object(c, "binary"), patch.object(c, "check_auth"), patch.object(c, "check_queue"),
              patch.object(c, "codex_state"), patch.object(c, "claude_state", return_value="busy"),
              patch.object(c, "codex_turn") as send):
            self.assertRaises(c.Stop, c.exchange, self.source, self.target, "codex", "message", "hello")
            send.assert_not_called()

    def test_payload_limits(self):
        for body in ["", "    ", "x"*4001, "a\x00b"]:
            self.assertRaises(c.Stop, c.exchange, self.source, self.target, "claude", "message", body)

    def test_order_lifecycle(self):
        order = c.Order(uuid4(), "json", ["checks"])
        order.reserve("abc", "claude", "check")
        digest = order.save('{"checks":["ok"]}')
        self.assertEqual(digest, c.hashlib.sha256(order.output.read_bytes()).hexdigest())
        order.update("confirmed")
        order.inspect()
        duplicate = c.Order(order.id, "json", ["checks"])
        self.assertRaises(c.Stop, duplicate.reserve, "def", "codex", "another")
        self.assertEqual(json.loads((order.path / "status.json").read_text())["state"], "confirmed")
        order.output.write_bytes(b"modified")
        self.assertRaises(c.Stop, order.inspect)

    def test_order_validation(self):
        order = c.Order(uuid4(), "json", ["checks"])
        order.reserve("test", "codex", "check")
        for body in ("", "no", "[]", '{"x":1}', '{"checks":[]}', '{"checks":NaN}',
                     '{"checks":1,"checks":2}', '{"checks":"   "}'):
            self.assertRaises(c.Stop, order.save, body)
            self.assertFalse(order.output.exists())

    def test_order_no_replace(self):
        order = c.Order(uuid4(), "md", ["# Review"])
        order.reserve("test", "codex", "check")
        self.assertRaises(c.Stop, order.save, "missing heading")
        order.output.write_text("original")
        self.assertRaises(FileExistsError, order.save, "# Review")
        self.assertEqual(order.output.read_text(), "original")

    def test_order_cannot_execute_message(self):
        order = c.Order(uuid4(), "txt", [])
        self.assertRaises(c.Stop, c.exchange, self.source, self.target,
                          "codex", "message", "hi", order=order)
        self.assertFalse(order.path.exists())
        self.assertRaises(c.Stop, c.Order, uuid4(), "ps1", [])

    def test_lost_receipt_keeps_artifact(self):
        order = c.Order(uuid4(), "txt", ["ready"])
        with (patch.object(c, "binary"), patch.object(c, "check_auth"), patch.object(c, "check_queue"),
              patch.object(c, "codex_state"), patch.object(c, "claude_state", return_value="idle"),
              patch.object(c, "attempt_id", return_value="abc"),
              patch.object(c, "codex_turn", side_effect=["SEND abc", c.Stop("timeout")]),
              patch.object(c, "ask", return_value="REPLY abc ready")):
            self.assertRaises(c.Stop, c.exchange, self.source, self.target,
                              "codex", "work-order", "review", order=order)
        self.assertEqual(order.record["state"], "saved")
        self.assertEqual(order.output.read_bytes(), b"ready\n")
        order.inspect()

    def test_execution_cli(self):
        uid = str(uuid4())
        args = ["courier.py", "--claude", self.source, "--codex", self.target, "--send", "--from", "codex",
                "--direct", "--kind", "work-order", "--execute", uid, "--format", "txt",
                "--message", "provide summary", "--require", "ready"]
        with (patch.object(c.sys, "argv", args), patch.object(c, "binary"),
              patch.object(c, "check_auth"), patch.object(c, "claude_state", return_value="idle"),
              patch.object(c, "attempt_id", return_value="abc"),
              patch.object(c, "ask", return_value="REPLY abc ready") as ask):
            def reply(cli, session, prompt, allow_idle):
                c._active.start("claude", session, prompt)
                return "REPLY " + c._active.id + " ready"
            ask.side_effect = reply
            with patch.object(c, "attempt_id", side_effect=lambda: c._active.id):
                c.main()
                self.assertRaises(c.Stop, c.main)
            ask.assert_called_once()
        with patch.object(c.sys, "argv", ["courier.py", "--order-status", uid]):
            c.main()
        self.assertFalse(list((self.home / ".courier").glob("*.lock")))


if __name__ == "__main__":
    unittest.main()
