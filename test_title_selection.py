"""Synthetic title-based handoffs. No real provider, profile or queue."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import courier as c
import chat_selection as cs
from courier import claude_state
from title_selection import claude_match
from dispatch_attempt import Halt, inspect


class Titles(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(contextlib.chdir(self.home))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        for k in ("CODEX_THREAD_ID", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            if k in os.environ:
                self.addCleanup(os.environ.__setitem__, k, os.environ.pop(k))
        self.dir = self.home / ".courier"
        self.proj = self.home / "Example"
        self.proj.mkdir()
        self.alt = self.home / "Other"
        self.alt.mkdir()
        self.title = "Example \u2022 Review"
        self.sid = str(uuid4())
        self.mode = "ok"
        self.enterContext(patch.object(c, "binary", side_effect=str))
        self.auth = self.enterContext(patch.object(c, "check_auth"))
        self.enterContext(patch.object(c, "check_queue"))
        self.enterContext(patch.object(c, "claude_state", return_value="unloaded"))
        self.state = self.enterContext(patch.object(c, "codex_state"))
        self.run = self.enterContext(patch.object(c, "run", side_effect=self.provider))

    def claude(self, project=None, sid=None):
        project, sid = project or self.proj, sid or self.sid
        root = cs.folder(project)
        root.mkdir(parents=True, exist_ok=True)
        path = root / (sid + ".jsonl")
        self.append(path, dict(type="agent-name", sessionId=sid, agentName=self.title),
                    dict(type="user", sessionId=sid, cwd=str(project),
                         message=dict(role="user", content="never disclose")))
        return path

    def append(self, path, *rows):
        with path.open("a", encoding="utf8") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")

    def codex(self, project=None, sid=None):
        project, sid = project or self.proj, sid or self.sid
        root = self.home / ".codex"
        path = root / "sessions" / ("rollout-" + sid + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.append(path, dict(type="session_meta", payload=dict(id=sid, cwd=str(project))))
        self.db = root / "state_5.sqlite"
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS threads(id,name,cwd,rollout_path,history_mode,archived)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?,'paginated',0)",
                       (sid, self.title, str(project), str(path)))
            db.commit()
        self.state.return_value = ("loaded", path)
        return path

    def provider(self, cli, action, *args):
        self.assertEqual(Path.cwd(), self.proj)
        self.assertEqual([p.stem for p in self.dir.glob("*.lock")], [self.sid])
        prompt = args[-1]
        packet = json.loads(prompt.splitlines()[-1])
        self.assertEqual(packet["sender"], "invoking caller")
        self.assertEqual(packet["recipient"], cli)
        self.assertNotIn("never disclose", prompt)
        mid = packet["id"]
        answer = "REPLY " + mid + " ok" if self.mode != "unlinked" else "unknown"
        if cli == "claude":
            self.assertEqual((action, args[0]), ("--resume", self.sid))
            if self.mode != "missing":
                self.append(self.path, dict(type="user", sessionId=self.sid, cwd=str(self.proj),
                                            message=dict(role="user", content=prompt)))
            return Mock(stdout=json.dumps(dict(session_id=self.sid, subtype="success", result=answer)))
        self.assertEqual((action, args[1]), ("queue", self.sid))
        event = lambda kind, **kw: dict(type="event_msg", payload=dict(type=kind, turn_id="t", **kw))
        user = lambda text, **kw: dict(type="response_item", payload=dict(
            type="message", role="user", content=[dict(type="input_text", text=text)], **kw))
        labels = dict(content_item_kinds=["environments.environment_context"],
                      content_item_metadata=[dict(provenance=dict(type="harness", hook=False))])
        self.append(self.path, event("task_started", turn_attribution=dict(turn_trigger="queue")),
                    user("date", internal_chat_message_metadata_passthrough=labels),
                    user(prompt), *([user("extra")] if self.mode == "batch" else []),
                    event("task_complete", last_agent_message=answer))
        return Mock(stdout=f"Queued message {uuid4()} for thread {self.sid}" + getattr(self, "suffix", ""))

    def invoke(self, dest, *options, mode="--send", title=None):
        args = ["courier.py", "--to", dest, "--title", title or self.title,
                "--message", "example", mode, *options]
        with (contextlib.chdir(self.home), contextlib.redirect_stdout(io.StringIO()) as out,
              patch.object(sys, "argv", args)):
            c.main()
        self.assertNotIn("never disclose", out.getvalue())
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def success(self, dest):
        preview = self.invoke(dest, mode="--preview")[0]
        self.auth.assert_not_called()
        self.assertFalse(self.dir.exists())
        self.assertEqual(preview["endpoints"], {dest: self.sid})
        self.assertEqual(preview["sender"], "invoking caller")
        for kind in ("message", "work-order"):
            result = self.invoke(dest, "--kind", kind)
            key = result[0]["id"]
            if kind == "message":
                self.assertEqual(key, preview["request_id"])
            self.assertEqual(result[-2]["reply_to"], key)
            self.assertEqual(result[-2]["body"], "ok")
            self.assertEqual(result[-1]["event"], "confirmed")
            state = inspect(self.dir, key)
            self.assertEqual(state["receipt_id"], key)
            self.assertEqual(state["state"], "confirmed")
            with self.assertRaisesRegex(c.Stop, "reserved"):
                self.invoke(dest, "--kind", kind)
        self.assertEqual(self.run.call_count, 2)
        self.assertFalse(list(self.dir.glob("*.lock")))

    def test_to_claude_no_sender(self):
        self.path = self.claude()
        self.success("claude")
        self.state.assert_not_called()
        self.assertFalse((self.home / ".codex").exists())

    def test_period_codex(self):
        self.suffix = "."
        self.test_to_codex_no_sender()

    def test_period_cold_codex(self):
        self.suffix = "."
        self.test_cold_codex()

    def test_to_codex_no_sender(self):
        self.path = self.codex()
        self.success("codex")
        self.assertFalse((self.home / ".claude").exists())

    def test_cold_codex(self):
        self.path = self.codex()
        self.state.return_value = ("unloaded", self.path)
        def wake(cli, target, dispatch, expected):
            dispatch()
            return "REPLY " + c._active.id + " ok"
        with patch.object(c, "wake", side_effect=wake):
            self.success("codex")

    def test_exact_and_ambiguous(self):
        for dest in ("codex", "claude"):
            create = getattr(self, dest)
            create()
            create(self.alt, str(uuid4()))
            for title in (self.title, self.title.lower(), self.title[:-1]):
                with self.assertRaises(Halt):
                    self.invoke(dest, title=title)
            preview = self.invoke(dest, "--project", str(self.proj), mode="--preview")[0]
            self.assertEqual(preview["endpoints"], {dest: self.sid})
            create(self.proj, str(uuid4()))
            with self.assertRaises(Halt):
                self.invoke(dest, "--project", str(self.proj))
        self.run.assert_not_called()

    def test_missing_history(self):
        for dest in ("codex", "claude"):
            getattr(self, dest)().unlink()
            with self.assertRaises(Halt):
                self.invoke(dest)
        self.run.assert_not_called()

    def test_rename_before_launch(self):
        self.path = self.claude()
        self.auth.side_effect = lambda *_: self.append(self.path, dict(
            type="custom-title", sessionId=self.sid, customTitle="changed"))
        with self.assertRaises(Halt):
            self.invoke("claude")
        self.run.assert_not_called()

    def test_codex_project_drift(self):
        self.path = self.codex()
        def change(*args):
            with contextlib.closing(sqlite3.connect(self.db)) as db:
                db.execute("UPDATE threads SET cwd=?", (str(self.alt),))
                db.commit()
        self.auth.side_effect = change
        with self.assertRaises(Halt):
            self.invoke("codex")
        self.run.assert_not_called()

    def failure(self, dest, mode, evidence):
        self.path = getattr(self, dest)()
        self.mode = mode
        key = self.invoke(dest, mode="--preview")[0]["request_id"]
        with self.assertRaises((c.Stop, Halt)):
            self.invoke(dest)
        status = inspect(self.dir, key)
        self.assertEqual(status["state"], "uncertain")
        self.assertEqual(status.get("delivery"), evidence)
        self.assertNotIn("reply_to", status)
        self.assertEqual((self.dir / (self.sid + ".lock")).read_text(), key)
        with self.assertRaisesRegex(c.Stop, "reserved"):
            self.invoke(dest)
        self.run.assert_called_once()

    def test_no_claude_input(self):
        self.failure("claude", "missing", None)

    def test_batched_codex(self):
        self.failure("codex", "batch", "queued")

    def test_unlinked_codex(self):
        self.failure("codex", "unlinked", "receipt_verified")

    def test_unlinked_claude(self):
        self.failure("claude", "unlinked", "receipt_verified")

    def test_queue_only(self):
        with patch.object(c, "wait_history", side_effect=c.Stop("missing")):
            self.failure("codex", "missing", "queued")

    def test_denied(self):
        self.path = self.claude()
        self.auth.side_effect = c.Stop("denied")
        with self.assertRaises(c.Stop):
            self.invoke("claude")
        self.run.assert_not_called()
        self.assertFalse(list(self.dir.glob("*.lock")))

    def test_new_title_collision_during_preflight(self):
        self.path = self.claude()
        other = self.claude(self.alt, str(uuid4()))
        old = other.read_bytes()
        other.unlink()
        self.auth.side_effect = lambda *_: other.write_bytes(old)
        with self.assertRaises(Halt):
            self.invoke("claude")
        self.run.assert_not_called()

    def test_existing_request_id_cross_direction(self):
        self.path = self.claude()
        result = self.invoke("claude")
        key = result[0]["id"]
        self.path = self.codex()
        with self.assertRaisesRegex(c.Stop, "reserved"):
            self.invoke("codex", "--request-id", key)
        self.run.assert_called_once()

    def test_unresolved_codex_only_blocks_that_recipient(self):
        with patch.object(c, "wait_history", side_effect=c.Stop("missing")):
            self.failure("codex", "missing", "queued")
        self.sid = str(uuid4())
        self.path = self.claude()
        from dispatch_attempt import Attempt
        summary = self.invoke("claude", mode="--preview")[0]
        Attempt(self.dir, summary, lambda: None).claim()

    def test_provider_busy_lock(self):
        self.path = self.codex()
        self.dir.mkdir()
        lock = self.dir / (self.sid + ".lock")
        lock.write_text("in use")
        with self.assertRaisesRegex(c.Stop, "locked"):
            self.invoke("codex")
        self.assertEqual(lock.read_text(), "in use")
        self.run.assert_not_called()

    def test_wrong_codex_metadata_id(self):
        self.bad_metadata(dict(id=str(uuid4()), cwd=str(self.proj)))

    def test_wrong_codex_metadata_project(self):
        self.bad_metadata(dict(id=self.sid, cwd=str(self.alt)))

    def bad_metadata(self, payload):
        self.path = self.codex()
        self.path.write_text(json.dumps(dict(type="session_meta", payload=payload)) + "\n")
        with self.assertRaises(Halt):
            self.invoke("codex")
        self.run.assert_not_called()
        self.assertFalse(self.dir.exists())

    def test_missing_malformed_or_conflicting_metadata(self):
        path = self.codex()
        header = path.read_text()
        for raw in ("", "bad\n", "{}\n", header.rstrip(), '{"type":"session_meta"}\n',
                    '{"type":"session_meta","payload":[]}\n', "{}\n" + header,
                    header + header.replace(self.sid, str(uuid4())),
                    header + header.replace(self.proj.name, self.alt.name),
                    header.replace(self.sid, 'bad", "id": "' + self.sid)):
            with self.subTest(raw=raw):
                path.write_text(raw)
                with self.assertRaises(Halt):
                    self.invoke("codex", mode="--preview")
        self.auth.assert_not_called()

    def test_history_change_after_auth(self):
        self.path = self.codex()
        def change(*_):
            self.path.write_bytes(self.path.read_bytes().replace(self.sid.encode(), str(uuid4()).encode()))
        self.auth.side_effect = change
        with self.assertRaises(Halt):
            self.invoke("codex")
        self.run.assert_not_called()

    def test_identical_metadata_after_resume(self):
        self.path = self.codex()
        self.append(self.path, dict(type="session_meta", payload=dict(id=self.sid, cwd=str(self.proj))))
        self.success("codex")

    def test_wrong_metadata_after_dispatch(self):
        self.path = self.codex()
        def dispatch(*args):
            result = self.provider(*args)
            self.append(self.path, dict(type="session_meta", payload=dict(id=str(uuid4()), cwd=str(self.proj))))
            return result
        self.run.side_effect = dispatch
        self.assert_unconfirmed()

    def test_wrong_project_after_linked_reply(self):
        self.path = self.codex()
        original = c.dispatch_attempt.Attempt.reply
        def corrupt(attempt, *args):
            original(attempt, *args)
            self.path.write_bytes(self.path.read_bytes().replace(self.proj.name.encode(), self.alt.name.encode()))
        with patch.object(c.dispatch_attempt.Attempt, "reply", corrupt):
            self.assert_unconfirmed()

    def assert_unconfirmed(self):
        key = self.invoke("codex", mode="--preview")[0]["request_id"]
        with self.assertRaises(Halt):
            self.invoke("codex")
        state = inspect(self.dir, key)
        self.assertEqual(state["state"], "uncertain")
        self.assertNotIn("confirmation", state)
        self.assertEqual((self.dir / (self.sid + ".lock")).read_text(), key)
        self.run.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows path comparison")
    def test_extended_index_and_plain_header(self):
        self.path = self.codex()
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE threads SET cwd=?,rollout_path=?",
                       ("\\\\?\\" + str(self.proj), "\\\\?\\" + str(self.path)))
            db.commit()
        for project in (str(self.proj), "\\\\?\\" + str(self.proj)):
            result = self.invoke("codex", "--project", project, mode="--preview")
            self.assertEqual(result[0]["project"], str(self.proj))
        self.success("codex")

    @unittest.skipUnless(os.name == "nt", "Windows path comparison")
    def test_extended_header_and_plain_index(self):
        self.path = self.codex()
        self.path.write_text(json.dumps(dict(type="session_meta", payload=dict(
            id=self.sid, cwd="\\\\?\\" + str(self.proj)))) + "\n")
        self.success("codex")

    @unittest.skipUnless(os.name == "nt", "Windows path comparison")
    def test_extended_claude_project_and_receipt(self):
        self.path = self.claude()
        original = self.path.read_text().splitlines()
        row = json.loads(original[1])
        row["cwd"] = "\\\\?\\" + str(self.proj)
        self.path.write_text(original[0] + "\n" + json.dumps(row) + "\n")
        original_append = self.append
        def append(path, entry):
            entry["cwd"] = row["cwd"]
            original_append(path, entry)
        self.append = append
        self.assertEqual(self.invoke("claude", "--project", row["cwd"])[-1]["event"], "confirmed")

    @unittest.skipUnless(os.name == "nt", "Windows path comparison")
    def test_windows_namespace_rules(self):
        # Pure spelling checks. Never contact a file server.
        self.assertEqual(cs.absolute_path(r"\\?\UNC\example\share\Project"),
                         Path(r"\\example\share\Project"))
        self.assertEqual(cs.absolute_path(r"\\?\c:\Project"), Path("C:/Project"))
        for value in (r".\Project", r"C:relative", r"\Project", r"\\.\C:\Project",
                      r"\\?\GLOBALROOT\Device\Disk", r"\\?\Volume{abc}\Project",
                      r"\\?\UNC\host", r"\\?\UNC\.\share", r"\\?\C:\foo\..\Project",
                      r"\\?\C:\Project.", r"\\?\C:\A:stream", r"\\server\pipe\name"):
            with self.subTest(value=value), self.assertRaises(Halt):
                cs.absolute_path(value)

    def relocated(self, count=1):
        self.path = self.claude()
        title = dict(type="custom-title", sessionId=self.sid, customTitle=self.title)
        old = dict(type="user", sessionId=self.sid, cwd=str(self.alt))
        current = dict(type="assistant", sessionId=self.sid, cwd=str(self.proj))
        self.path.write_bytes(b"")
        self.append(self.path, title, dict(type="agent-name", sessionId=self.sid, agentName=self.title),
                    *([old] * count), *([current] * (102 if count > 1 else 1)),
                    dict(current, cwd=str(self.proj / "child")))
        self.session = self.home / ".claude/sessions/42.json"
        self.session.parent.mkdir()
        self.agent = dict(pid=42, kind="interactive", sessionId=self.sid, name=self.title, cwd=str(self.proj))
        self.session.write_text(json.dumps(self.agent))
        c.claude_state.return_value = "idle"

    def test_relocated_named_and_inventory(self):
        self.relocated(1190)
        self.assertRaises(Halt, cs.metadata, self.path, self.proj)
        chats, skipped = cs.inventory(self.proj, named=True)
        self.assertEqual(([item["session"] for item in chats], skipped), ([self.sid], 0))
        for flags in ([], ["--project", str(self.proj)]):
            result = self.invoke("claude", *flags, mode="--preview")[0]
            self.assertEqual(result["project"], str(self.proj))
        self.run.assert_not_called()
        c.claude_state.assert_not_called()
        self.assertEqual(self.invoke("claude", "--project", str(self.proj))[-1]["event"], "confirmed")

    def test_relocated_missing_and_conflicting(self):
        self.relocated()
        self.session.unlink()
        self.assertRaisesRegex(Halt, "relocated", self.invoke, "claude")
        for bad in (dict(pid=43), dict(name="Different"), dict(kind="background"),
                    dict(sessionId=str(uuid4())), dict(cwd=str(self.alt)), dict(cwd=str(self.proj / "child"))):
            self.session.write_text(json.dumps(self.agent | bad))
            self.assertRaises(Halt, self.invoke, "claude")
        self.session.write_text(json.dumps(self.agent))
        self.session.with_name("43.json").write_text(json.dumps(dict(self.agent, pid=43)))
        self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_not_called()

    def test_relocated_wrong_scope_and_duplicates(self):
        self.relocated()
        cs.folder(self.alt).mkdir()
        self.assertRaises(Halt, self.invoke, "claude", "--project", str(self.alt))
        duplicate = cs.folder(self.alt) / self.path.name
        duplicate.write_text("{}\n")
        self.assertRaises(Halt, self.invoke, "claude", "--project", str(self.proj))
        self.run.assert_not_called()

    def test_relocated_requires_owned_project_history(self):
        self.relocated()
        rows = list(cs.rows(self.path.read_bytes()))
        for changes in (dict(isSidechain=True), dict(isMeta=True), dict(sessionId=str(uuid4())),
                        dict(cwd=str(self.alt))):
            self.path.write_bytes(b"")
            self.append(self.path, *rows[:3], rows[3] | changes, rows[4])
            self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_not_called()

    def test_relocated_no_unloaded_or_busy_resume(self):
        self.relocated()
        for states in (["unloaded"], ["busy"], ["wrong-project"], ["idle", "unloaded"],
                       ["idle", "idle", "busy"]):
            c.claude_state.side_effect = states
            self.assertRaises(c.Stop, self.invoke, "claude", "--request-id", uuid4().hex[:24])
        self.run.assert_not_called()

    def test_relocated_process_ownership(self):
        self.relocated()
        def owner():
            return claude_match(self.title, self.proj, {})[2]["ownership"]
        self.agent["startedAt"] = 1234
        self.session.write_text(json.dumps(self.agent))
        original = owner()
        replacement = self.session.with_suffix(".tmp")
        replacement.write_text(json.dumps(dict(self.agent, heartbeat=5)))
        replacement.replace(self.session)
        self.assertEqual(original, owner())
        self.session.write_text(json.dumps(dict(self.agent, startedAt=5678)))
        self.assertNotEqual(original, owner())
        self.session.unlink()
        self.session.with_name("43.json").write_text(json.dumps(dict(self.agent, pid=43)))
        self.assertNotEqual(original, owner())

    @unittest.skipUnless(os.name == "nt", "Windows paths")
    def test_relocated_case_only_stays_original(self):
        path = self.claude()
        raw = path.read_bytes().replace(b"Example", b"example")
        path.write_bytes(raw)
        self.assertNotIn("relocation", cs.metadata(path, self.proj, named=True))

    def test_relocated_inherited_owner(self):
        self.relocated()
        standalone = claude_match(self.title, self.proj, {})[2]["ownership"]
        child = self.path.with_name(str(uuid4()) + ".jsonl")
        child.write_bytes(self.path.read_bytes())
        self.append(child, dict(type="custom-title", sessionId=child.stem, customTitle="Child"))
        inherited = claude_match(self.title, self.proj, {})[2]["ownership"]
        self.assertNotEqual(standalone, inherited)
        self.session.unlink()
        self.session.with_name("43.json").write_text(json.dumps(dict(self.agent, pid=43)))
        self.assertNotEqual(inherited, claude_match(self.title, self.proj, {})[2]["ownership"])

    def test_relocated_live_identity(self):
        self.relocated()
        self.agent.update(startedAt=1234, status="idle")
        self.session.write_text(json.dumps(self.agent))
        record = claude_match(self.title, self.proj, {})[2]
        self.run.side_effect = None
        with contextlib.chdir(self.proj), patch.object(c, "_active", Mock(named=True, selection=Mock(record=record))):
            def state(agent):
                self.run.return_value = Mock(stdout=json.dumps([agent]))
                return claude_state("claude", self.sid)
            self.assertEqual(state(self.agent), "idle")
            for field in ("pid", "name", "startedAt"):
                self.assertNotEqual(state({k:v for k,v in self.agent.items() if k != field}), "idle")
            for change in (dict(pid=43), dict(pid=42.0), dict(startedAt=1235),
                           dict(name="different"), dict(cwd=str(self.alt))):
                self.assertNotEqual(state(self.agent | change), "idle")

    def test_relocated_inventory_skips_invalid(self):
        self.relocated()
        normal = self.claude(sid=str(uuid4()))
        for raw in ("{", "[]", '{"pid":42,"pid":42}'):
            self.session.write_text(raw)
            chats, skipped = cs.inventory(self.proj, named=True)
            self.assertEqual(([item["session"] for item in chats], skipped), ([normal.stem], 1))

    def test_relocated_receipt_drift(self):
        self.relocated()
        def change(*args):
            result = self.provider(*args)
            self.session.unlink()
            return result
        self.run.side_effect = change
        self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_called_once()

    def fork(self):
        self.path = self.claude()
        other = self.path.with_name(str(uuid4()) + ".jsonl")
        self.append(self.path, *(dict(type="assistant", sessionId=self.sid,
                    cwd=str(self.proj / "inside")) for _ in range(178)))
        other.write_bytes(self.path.read_bytes())
        self.append(self.path, dict(type="assistant", sessionId=self.sid, cwd=str(self.alt)))
        self.append(other, dict(type="custom-title", sessionId=self.sid, customTitle=self.title),
                    dict(type="agent-name", sessionId=self.sid, agentName=self.title),
                    dict(type="custom-title", sessionId=self.sid, customTitle="Earlier"),
                    dict(type="custom-title", sessionId=other.stem, customTitle="Different"))
        return other

    def test_fork_owned_title_changed_cwd(self):
        other = self.fork()
        prior = other.read_bytes()
        chats, skipped = cs.inventory(self.proj, named=True)
        self.assertEqual(([chat["session"] for chat in chats], skipped), ([self.sid], 1))
        self.assertRaises(Halt, cs.metadata, self.path, self.proj)
        self.success("claude")
        self.assertEqual(other.read_bytes(), prior)

    def test_fork_wrong_receipt_project(self):
        self.fork()
        original = self.append
        def moved(path, row):
            row["cwd"] = str(self.alt / "no-access-needed")
            original(path, row)
        self.append = moved
        self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_called_once()
        attempt, = (self.dir / "attempts").iterdir()
        status = inspect(self.dir, attempt.name)
        self.assertEqual(status["state"], "uncertain")
        self.assertNotIn("receipt_id", status)

    def test_fork_foreign_never_cached(self):
        other = self.fork()
        cache = {}
        for requested in ("Unrelated", self.title):
            c.title_selection.claude_title(other, cache, requested)
            self.assertFalse(cache)

    def test_fork_foreign_not_superseded(self):
        other = self.fork()
        previous = other.read_bytes()
        for row in (dict(type="custom-title", sessionId=self.sid, customTitle=self.title),
                    dict(type="custom-title", sessionId=other.stem, customTitle=self.title),
                    dict(type="agent-name", sessionId=other.stem, agentName=" "),
                    dict(type="agent-name", sessionId=other.stem, agentName="Other", isSidechain=True)):
            other.write_bytes(previous)
            self.append(other, row)
            self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_not_called()

    def test_fork_wrong_owner(self):
        other = self.fork()
        self.append(other, self.foreign_title(self.title),
                    dict(type="custom-title", sessionId=other.stem, customTitle="Different"))
        self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_not_called()

    def test_fork_reject_linked_history(self):
        other = self.fork()
        os.link(other, self.home / "alias")
        self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_not_called()

    def test_fork_live_state_still_required(self):
        self.fork()
        for blocked in ("wrong-project", "busy"):
            c.claude_state.return_value = blocked
            self.assertRaises(c.Stop, self.invoke, "claude", "--request-id", uuid4().hex[:24])
        self.run.assert_not_called()

    def test_fork_wrong_bucket(self):
        other = self.fork()
        directory = cs.folder(self.alt)
        directory.mkdir()
        other.rename(directory / other.name)
        self.assertRaises(Halt, self.invoke, "claude")
        self.invoke("claude", "--project", str(self.proj), mode="--preview")

    def test_fork_mixed_candidate_and_duplicate(self):
        self.fork()
        self.assertRaises(Halt, self.invoke, "claude", title="Different")
        self.claude(self.proj, str(uuid4()))
        self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_not_called()

    def test_fork_drift_before_send(self):
        other = self.fork()
        self.auth.side_effect = lambda *_: self.append(other, dict(
            type="agent-name", sessionId=other.stem, agentName="Another"))
        self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_not_called()

    def test_fork_receipt_title_drift(self):
        other = self.fork()
        def drift(*args):
            result = self.provider(*args)
            self.append(other, dict(type="agent-name", sessionId=self.sid, agentName=self.title))
            return result
        self.run.side_effect = drift
        self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_called_once()

    def test_fork_malformed_later_cwd(self):
        self.fork()
        original = self.path.read_bytes()
        bad = ["relative", None, str(self.alt / ".." / "x")]
        if os.name == "nt":
            bad.extend([r"\\server\share", r"\\.\C:\dir", r"C:\dir:stream"])
        for value in bad:
            self.path.write_bytes(original)
            self.append(self.path, dict(type="assistant", sessionId=self.sid, cwd=value))
            self.assertRaises(Halt, self.invoke, "claude")
        self.run.assert_not_called()

    def foreign_title(self, title):
        return dict(type="custom-title", sessionId=str(uuid4()), customTitle=title)

    def test_foreign_title_in_unrelated_session(self):
        self.path = self.claude()
        other = self.claude(self.alt, str(uuid4()))
        other.write_text(other.read_text().replace(json.dumps(self.title), '"other"'))
        self.append(other, self.foreign_title("foreign"))
        self.success("claude")

    def test_foreign_matching_title_blocks(self):
        self.path = self.claude()
        other = self.claude(self.alt, str(uuid4()))
        other.write_text(other.read_text().replace(json.dumps(self.title), '"other"'))
        self.append(other, self.foreign_title(self.title))
        with self.assertRaises(Halt):
            self.invoke("claude")
        self.run.assert_not_called()

    def test_foreign_conflict_on_target_blocks(self):
        self.path = self.claude()
        self.append(self.path, self.foreign_title("different"))
        with self.assertRaises(Halt):
            self.invoke("claude")
        self.run.assert_not_called()

    def test_empty_project_never_expands_to_all_projects(self):
        self.path = self.codex()
        with self.assertRaises(Halt):
            self.invoke("codex", "--project", "")
        self.run.assert_not_called()

    def test_foreign_matching_title_appears_during_preflight(self):
        self.path = self.claude()
        other = self.claude(self.alt, str(uuid4()))
        other.write_text(other.read_text().replace(json.dumps(self.title), '"other"'))
        self.auth.side_effect = lambda *_: self.append(other, self.foreign_title(self.title))
        with self.assertRaises(Halt):
            self.invoke("claude")
        self.run.assert_not_called()
