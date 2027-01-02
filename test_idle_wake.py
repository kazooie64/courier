"""Disposable Stop events only. No real settings, provider or mail."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from uuid import uuid4

import idle_wake as wake
import push_identity

real_hook = wake.inbox.hook


@unittest.skipUnless(os.name == "nt", "Windows listener")
class Wake(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.home / ".claude"),
                                     CODEX_HOME=str(self.home / ".codex")))
        self.sid = str(uuid4())
        self.path = wake.cs.folder(self.home) / (self.sid + ".jsonl")
        self.path.parent.mkdir(parents=True)
        self.path.touch()
        self.registry = self.home / ".claude/sessions" / f"{os.getpid()}.json"
        self.registry.parent.mkdir()
        self.agent = dict(sessionId=self.sid, pid=os.getpid(), kind="interactive",
                          cwd=str(self.home), startedAt=1, name="Synthetic", status="idle")
        self.registry.write_text(json.dumps(self.agent))
        self.event = dict(hook_event_name="Stop", stop_hook_active=False, agent_type="manager",
                          session_id=self.sid, transcript_path=str(self.path), cwd=str(self.home),
                          last_assistant_message="private prior reply")
        self.config = self.enterContext(patch.object(wake.push_hooks, "configure"))
        self.hook = self.enterContext(patch.object(wake.inbox, "hook"))
        self.output = wake.inbox.notification(dict(ticket="a"*24, sender=dict(provider="codex"),
                                                   message="example", marker="marker"), "Stop")
        self.hook.return_value = self.output
        self.pending = self.enterContext(patch.object(wake, "pending", return_value=True))
        self.alive = Mock(side_effect=[True, True, False])
        self.enterContext(patch.object(wake, "listener", side_effect=lambda *_: contextlib.nullcontext(self.alive)))

    def invoke(self, success=False, **changes):
        out, err = io.StringIO(), io.StringIO()
        raw = json.dumps(self.event | changes).encode()
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wake.main()
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(code, 2 if success else 0)
        self.assertEqual(out.getvalue(), self.output["hookSpecificOutput"]["additionalContext"] + "\n"
                         if success else "")

    def test_single_wake_without_ack(self):
        self.invoke(True)
        self.hook.assert_called_once()
        self.assertNotIn("last_assistant_message", self.hook.call_args.args[0])
        self.assertEqual(self.config.call_args_list, [call(self.home, "check-wake")] * 3)

    def seed(self, state="offered", sid=None):
        self.path.write_text(json.dumps(dict(type="user", sessionId=self.sid, cwd=str(self.home))) + "\n"
                             + json.dumps(dict(type="custom-title", sessionId=self.sid,
                                               customTitle="Synthetic")) + "\n")
        recipient = push_identity.recipient("Synthetic", str(self.home))
        ticket = "b"*24
        marker = f"COURIER RECEIPT {ticket} " + "c"*32
        with wake.inbox.transaction(wake.inbox.database(True), True) as db:
            for index, key in enumerate((ticket, "d"*24), 1):
                record = dict(ticket=key, sequence=index, recipient=recipient, sender=dict(provider="codex"),
                              project=str(self.home), created=1, message="synthetic", queued_at=2,
                              expires=4102444800, state="queued")
                if index == 1:
                    record.update(state=state, marker=marker, recipient=dict(recipient, session=sid or self.sid))
                record["binding"] = wake.inbox.digest(wake.inbox.scope(record))
                wake.inbox.save(db, record)
        return marker

    def test_guarded_rearm(self):
        for state in ("offered", "acknowledged"):
            marker = self.seed(state)
            self.alive.side_effect = [True, True, True, False]
            self.hook.side_effect = real_hook
            out = wake.listen(dict(self.event, stop_hook_active=True,
                                   last_assistant_message="COURIER ANSWER old\n" + marker))
            self.assertIn("COURIER RECEIPT " + "d"*24, out)
            self.assertNotIn(marker, out)
            self.assertEqual(self.alive.call_args_list[0], call(wake.POLL))
            with wake.inbox.transaction(wake.inbox.database()) as db:
                prior = wake.inbox.load(wake.inbox.lookup(db, "b"*24))
                self.assertEqual(prior["state"], state)
                self.assertNotIn("untrusted_answer", prior)
                self.assertEqual(wake.inbox.lookup(db, "d"*24)["state"], "offered")
            self.alive.reset_mock()

    def test_guarded_waits_through_approval(self):
        marker = self.seed()
        states = iter(["approval", "busy", "idle"])
        def tick(delay):
            if delay:
                self.registry.write_text(json.dumps(dict(self.agent, status=next(states))))
            return True
        self.alive.side_effect = tick
        self.invoke(True, stop_hook_active=True, last_assistant_message=marker)
        self.pending.assert_called_once()
        self.hook.assert_called_once()
        self.assertNotIn("last_assistant_message", self.hook.call_args.args[0])
        self.assertEqual(self.alive.call_args_list.count(call(wake.POLL)), 3)

    def test_guarded_rejections(self):
        marker = self.seed()
        for text in (marker[:-1]+"f", marker+" extra", marker+"\nmore"):
            self.invoke(stop_hook_active=True, last_assistant_message=text)
        for changes in (dict(agent_id="x"), dict(agent_transcript_path="x")):
            self.invoke(stop_hook_active=True, last_assistant_message=marker, **changes)
        for changes in (dict(state="queued"), dict(state="held"), dict(sid=str(uuid4()))):
            self.invoke(stop_hook_active=True, last_assistant_message=self.seed(**changes))
        self.alive.assert_not_called()
        self.hook.assert_not_called()

    def test_ignore(self):
        for changes in (dict(agent_id="a"), dict(agent_transcript_path="x"),
                        dict(hook_event_name="PostToolUse"), dict(stop_hook_active=True)):
            self.invoke(**changes)
        self.config.assert_not_called()
        self.invoke(transcript_path=str(self.home / self.path.name))
        self.invoke(session_id=str(uuid4()))
        self.hook.assert_not_called()

    def test_opt_out(self):
        self.config.side_effect = [ValueError(), None, ValueError()]
        self.invoke()
        self.invoke()
        self.hook.assert_not_called()

    def test_busy_then_idle(self):
        states = iter(["busy", "approval", "dialog", None, "idle"])
        def tick(delay):
            if delay:
                self.registry.write_text(json.dumps(dict(self.agent, status=next(states))))
            return True
        self.alive.side_effect = tick
        self.invoke(True)
        self.pending.assert_called_once()
        self.assertEqual(self.alive.call_count, 6)

    def test_disabled_without_mail(self):
        self.pending.return_value = False
        self.config.side_effect = [None, ValueError()]
        self.invoke()
        self.alive.assert_called_once()
        self.pending.assert_not_called()

    def test_locked_writer_releases_then_offers_once(self):
        path = wake.inbox.database(create=True)
        ticks = []
        with contextlib.closing(wake.sqlite3.connect(path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            def tick(seconds):
                if seconds:
                    ticks.append(seconds)
                    if len(ticks) == 2:
                        writer.rollback()
                    return len(ticks) <= 2
                return True
            def claim(event, *, can_offer):
                with wake.inbox.transaction(path):
                    self.assertTrue(can_offer())
                    return self.output
            self.alive.side_effect = tick
            self.hook.side_effect = claim
            self.invoke(True)
            self.assertEqual(self.hook.call_count, 2)
            self.assertEqual(self.pending.call_count, 2)

    def test_other_database_errors_stop_the_listener(self):
        self.hook.side_effect = wake.sqlite3.OperationalError("unrelated failure")
        self.invoke()
        self.hook.assert_called_once()

    def test_late_busy(self):
        def busy(_):
            self.registry.write_text(json.dumps(dict(self.agent, status="busy")))
            return True
        self.pending.side_effect = busy
        self.invoke()
        self.hook.assert_not_called()

    def test_busy_inside_claim(self):
        def offer(event, *, can_offer):
            self.registry.write_text(json.dumps(dict(self.agent, status="busy")))
            self.assertFalse(can_offer())
        self.alive.side_effect = [True, True, True, False]
        self.hook.side_effect = offer
        self.invoke()
        self.hook.assert_called_once()

    def test_change(self):
        def change(_):
            self.registry.write_text(json.dumps(dict(self.agent, startedAt=2)))
            return True
        self.pending.side_effect = change
        self.invoke()
        self.hook.assert_not_called()

    def test_disappeared(self):
        self.alive.side_effect = lambda _: self.registry.unlink() or True
        self.invoke()
        self.hook.assert_not_called()

    def test_timeout(self):
        with patch.object(wake, "MAX_WAIT", 0):
            self.invoke()
        self.alive.assert_not_called()
        self.hook.assert_not_called()

    def test_no_offer_or_error(self):
        self.hook.return_value = None
        self.invoke()
        self.hook.assert_called_once()
        self.alive.side_effect = [True, True, False]
        self.hook.side_effect = ValueError("sensitive")
        self.invoke()
        self.assertEqual(self.hook.call_count, 2)


@unittest.skipUnless(os.name == "nt", "Windows listener")
class Singleton(unittest.TestCase):
    def test_release(self):
        args = (str(uuid4()), os.getpid())
        with wake.listener(*args) as alive:
            self.assertTrue(alive(0))
            with wake.listener(*args) as other:
                self.assertIsNone(other)
        with wake.listener(*args) as again:
            self.assertTrue(again(0))
