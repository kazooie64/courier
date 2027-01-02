"""Offline fixtures for pushes while an exact recipient is still working."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import chat_selection as cs
from dispatch_attempt import Halt
import push_hooks
import push_identity as access
import title_selection as ts


class Routing(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        for key, directory in (("CLAUDE_CONFIG_DIR", ".claude"), ("CODEX_HOME", ".codex")):
            prior = os.environ.get(key)
            if prior is None:
                self.addCleanup(os.environ.pop, key, None)
            else:
                self.addCleanup(os.environ.__setitem__, key, prior)
            os.environ[key] = str(self.home / directory)
        self.origin = self.home / "old"
        self.project = self.home / "active"
        self.sub = self.project / "work"
        self.origin.mkdir()
        self.sub.mkdir(parents=True)
        self.sid = str(uuid4())
        self.path = cs.folder(self.project) / (self.sid + ".jsonl")
        self.path.parent.mkdir(parents=True)
        self.name = "Team · Inbox"
        self.live = self.home / ".claude/sessions/42.json"
        self.live.parent.mkdir()
        self.agent = dict(sessionId=self.sid, pid=42, kind="interactive", name=self.name,
                          cwd=str(self.project), startedAt=1201, status="busy")
        self.live.write_text(json.dumps(self.agent))
        self.append(self.origin)
        self.append(self.project)
        with self.path.open("a") as f:
            print(json.dumps(dict(type="custom-title", sessionId=self.sid, customTitle=self.name)), file=f)
        self.event = dict(session_id=self.sid, transcript_path=str(self.path), cwd=str(self.sub),
                          hook_event_name="PostToolUse", agent_type="manager")

    def append(self, cwd):
        with self.path.open("a") as f:
            print(json.dumps(dict(type="assistant", sessionId=self.sid, cwd=str(cwd))), file=f)

    def test_growth_during_every_lookup(self):
        stamp = ts.stamp
        def append_and_stamp(path):
            result = stamp(path)
            if path == self.path:
                self.append(self.sub)
            return result
        with patch.object(ts, "stamp", side_effect=append_and_stamp):
            pin = access.recipient(self.name)
            access.verify(pin)
            access.verify(pin, self.event)
            self.assertRaises(Halt, ts.claude_match, self.name, None, {})

    def test_unchanged_heartbeat_and_restarted_process(self):
        pin = access.recipient(self.name, self.project)
        self.live.write_text(json.dumps(dict(self.agent, updatedAt=333)))
        access.verify(pin, self.event)
        self.live.write_text(json.dumps(dict(self.agent, startedAt=1234)))
        self.assertRaises(access.Replaced, access.verify, pin, self.event)
        self.assertRaises(Halt, access.verify, pin)
        access.verify(access.recipient(self.name), self.event)

    def test_changed_hook_or_history(self):
        pin = access.recipient(self.name)
        for change in (dict(session_id=str(uuid4())), dict(agent_id="other"),
                       dict(cwd=str(self.origin)), dict(transcript_path=str(self.live))):
            self.assertRaises(Halt, access.verify, pin, self.event | change)
        old = self.path.read_bytes()
        self.path.write_bytes(old.replace(b"assistant", b"ASSISTANT", 1))
        self.assertRaises(Halt, access.verify, pin, self.event)
        self.path.write_bytes(old)
        with self.path.open("a") as f:
            print(json.dumps(dict(type="custom-title", sessionId=self.sid, customTitle="new")), file=f)
        self.assertRaises(Halt, access.verify, pin, self.event)

    def test_deferred_move_requires_active_receiver(self):
        raw = self.live.read_bytes()
        self.live.unlink()
        self.assertRaises(Halt, ts.claude_match, self.name, self.project, {})
        self.assertRaises(Halt, access.recipient, self.name)
        pin = access.recipient(self.name, self.project)
        self.assertIsNone(pin["process"])
        access.verify(pin)
        self.assertRaises(Halt, access.verify, pin, self.event)
        self.live.write_bytes(raw)
        access.verify(pin, self.event)

    def test_setup_preserves_other_hooks_and_permissions(self):
        folder = self.home / ".claude"
        scripts = folder / "skills/courier/scripts"
        scripts.mkdir(parents=True)
        for name in ("active_inbox.py", "push_identity.py"):
            (scripts / name).touch()
        path = folder / "settings.json"
        old = dict(permissions={"deny": ["example"]}, hooks={"Stop": [{"hooks": []}]})
        path.write_bytes(json.dumps(old).encode())
        result = push_hooks.configure(self.home, "enable")
        self.assertEqual(json.loads(Path(result["backup"]).read_bytes()), old)
        self.assertTrue(push_hooks.configure(self.home, "check")["configured"])
        self.assertFalse(push_hooks.configure(self.home, "enable")["changed"])
        self.assertTrue(push_hooks.configure(self.home, "remove")["changed"])
        self.assertEqual(json.loads(path.read_bytes()), old)
        path.write_text('{"disableAllHooks":true}')
        self.assertRaises(ValueError, push_hooks.configure, self.home, "enable")
