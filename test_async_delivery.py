"""Async CLI tests. Only synthetic histories, provider doubles and local Python."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import async_delivery as bg
import chat_selection as cs
import courier as c
import dispatch_attempt as d
from install_skill import RUNTIME


def selected_skill(turn):
    return dict(type="response_item", payload=dict(
        type="message", role="user",
        content=[dict(type="input_text", text="<skill>\nRetrieve the ticket.\n</skill>")],
        internal_chat_message_metadata_passthrough=dict(
            turn_id=turn, content_item_kinds=["skills.selected_skill_instructions"],
            content_item_metadata=[dict(provenance=dict(type="skills"))])))


class CallbackHistory(unittest.TestCase):
    def test_selected_skill_scope(self):
        ticket = uuid4().hex[:24]
        prompt = bg.notice(ticket)
        turn = str(uuid4())
        start = dict(type="event_msg", payload=dict(type="task_started", turn_id=turn,
                     turn_attribution=dict(turn_trigger="queue")))
        end = dict(type="event_msg", payload=dict(type="task_complete", turn_id=turn,
                   last_agent_message="Displayed"))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        history = Path(self.enterContext(tempfile.TemporaryDirectory())) / "turn.jsonl"

        def read(*extra, before=False, key=ticket, text=prompt):
            sent = dict(type="response_item", payload=dict(type="message", role="user",
                        content=[dict(type="input_text", text=text)]))
            items = [*extra, sent] if before else [sent, *extra]
            history.write_text("".join(json.dumps(x) + "\n" for x in [start, *items, end]))
            return c.wait_history(history, 0, text, timeout=1, callback_id=key)

        note = selected_skill(turn)
        self.assertEqual(read(note), "Displayed")
        for kwargs in (dict(before=True), dict(key=None), dict(key=uuid4().hex[:24]),
                       dict(text="ordinary"), dict(text=prompt + " extra")):
            self.assertRaisesRegex(c.Stop, "batched", read, note, **kwargs)
        forged = selected_skill(turn)
        del forged["payload"]["internal_chat_message_metadata_passthrough"]
        mixed = selected_skill(turn)
        mixed["payload"]["content"].append(dict(type="input_text", text="extra"))
        for invalid in (forged, mixed, selected_skill("different"), selected_skill(None)):
            self.assertRaisesRegex(c.Stop, "batched", read, invalid)
        for field, value in (("content_item_kinds", ["user.text"]),
                             ("content_item_metadata", [{"provenance": {"type": "user"}}]),
                             ("content_item_kinds", ["skills.selected_skill_instructions", "user.text"]),
                             ("content_item_metadata", [])):
            invalid = selected_skill(turn)
            invalid["payload"]["internal_chat_message_metadata_passthrough"][field] = value
            self.assertRaisesRegex(c.Stop, "batched", read, invalid)
        self.assertRaisesRegex(c.Stop, "batched", read, note, forged)
        self.assertRaisesRegex(c.Stop, "batched", read, note, note)


class Background(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cwd = self.home / "caller"
        self.cwd.mkdir()
        self.enterContext(contextlib.chdir(self.cwd))
        self.project = self.home / "receiver"
        self.project.mkdir()
        self.cid, self.dest = str(uuid4()), str(uuid4())
        for key, value in dict(HOME=str(self.home), USERPROFILE=str(self.home),
                               CODEX_THREAD_ID=self.cid, CODEX_HOME=None, CLAUDE_CONFIG_DIR=None,
                               CLAUDE_SESSION_ID=None, CLAUDE_CODE_SESSION_ID=None).items():
            if key in os.environ:
                self.addCleanup(os.environ.__setitem__, key, os.environ[key])
            else:
                self.addCleanup(os.environ.pop, key, None)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.root = self.home / ".courier"
        self.history = self.add_origin(self.cid)
        self.claude = cs.folder(self.project) / (self.dest + ".jsonl")
        self.claude.parent.mkdir(parents=True)
        self.append(self.claude, dict(type="custom-title", sessionId=self.dest, customTitle="Example"),
                    dict(type="user", sessionId=self.dest, cwd=str(self.project)))
        self.options = ["--to", "claude", "--title", "Example", "--async", "--message", "private request"]
        self.enterContext(patch.object(c, "binary", side_effect=str))
        self.enterContext(patch.object(c, "check_auth"))
        self.enterContext(patch.object(c, "check_queue"))
        self.enterContext(patch.object(c, "app_server", return_value=dict(id=self.cid, cwd=str(self.cwd))))
        self.enterContext(patch.object(c, "claude_state", return_value="unloaded"))
        self.run = self.enterContext(patch.object(c, "run", side_effect=self.provider))
        self.mode = "ok"
        self.calls = []

    def add_origin(self, sid):
        root = self.home / ".codex"
        path = root / "sessions" / ("rollout-" + sid + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.append(path, dict(type="session_meta", payload=dict(id=sid, cwd=str(self.cwd))))
        with contextlib.closing(sqlite3.connect(root / "state_5.sqlite")) as db:
            db.execute("CREATE TABLE IF NOT EXISTS threads(id,name,cwd,rollout_path,history_mode,archived)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,0)",
                       (sid, "Origin", str(self.cwd), str(path), "paginated"))
            db.commit()
        return path

    @staticmethod
    def append(path, *rows):
        with path.open("a", encoding="utf8") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")

    def cli(self, *args):
        with patch.object(sys, "argv", ["courier.py", *args]), contextlib.redirect_stdout(io.StringIO()) as out:
            c.main()
        return json.loads(out.getvalue().splitlines()[-1])

    def submit(self):
        def capture(cmd, **kw):
            self.job = json.load(kw["stdin"])
            self.assertNotIn("private request", str(cmd) + str(kw["env"]))
            self.assertEqual(kw["env"]["CODEX_THREAD_ID"], self.cid)
        with patch.object(subprocess, "Popen", side_effect=capture):
            event = self.cli(*self.options, "--send")
        self.assertEqual(event["event"], "ticket")
        self.assertNotIn("Example", json.dumps(event))
        self.assertEqual(event["return_id"], self.cid)
        self.assertEqual(event["return_name"], "Origin")
        self.key = event["id"]
        self.run.assert_not_called()

    def status(self):
        return d.inspect(self.root, self.key)

    def work(self):
        with (contextlib.chdir(self.cwd), patch.object(sys, "stdin"), patch.object(sys, "argv"),
              contextlib.redirect_stdout(io.StringIO())):
            bg.worker(c, self.job)

    def provider(self, cli, action, *args):
        self.calls.append(action)
        if cli == "claude":
            self.assertEqual((action, args[0]), ("--resume", self.dest))
            if self.mode == "interrupted":
                raise KeyboardInterrupt
            if self.mode != "missing":
                self.append(self.claude, dict(type="user", sessionId=self.dest, cwd=str(self.project),
                            message=dict(role="user", content=args[-1])))
            if self.mode == "twice":
                self.append(self.claude, dict(type="user", sessionId=self.dest, cwd=str(self.project),
                            message=dict(role="user", content=args[-1])))
            key = "wrong" if self.mode == "wrong" else self.key
            return Mock(stdout=json.dumps(dict(session_id=self.dest, subtype="success",
                                               result=f"REPLY {key} private answer: forward me")))
        self.assertEqual((cli, action), ("codex", "queue"))
        self.assertEqual(args, ("--thread", self.cid, "--resume", "--message", bg.notice(self.key)))
        self.assertNotIn("private", args[-1])
        self.assertNotIn("Example", args[-1])
        if self.mode == "timeout":
            raise subprocess.TimeoutExpired("queue", 75)
        if self.mode == "ok":
            self.append(self.history,
                        dict(type="event_msg", payload=dict(type="task_started", turn_id="T",
                             turn_attribution=dict(turn_trigger="queue"))),
                        dict(type="response_item", payload=dict(type="message", role="user",
                             content=[dict(type="input_text", text=args[-1])])),
                        selected_skill("T"),
                        dict(type="event_msg", payload=dict(type="task_complete", turn_id="T")))
        target = self.cid if self.mode != "bad_ack" else str(uuid4())
        queue_id = "00000000-0000-0000-0000-000000000000" if self.mode == "nil_ack" else uuid4()
        suffix = getattr(self, "suffix", "")
        return Mock(stdout=f"Queued message {queue_id} for thread {target}" + suffix)

    def test_scoped_return_after_topic_change(self):
        self.submit()
        self.append(self.history, dict(type="event_msg", payload=dict(type="task_started", turn_id="new")))
        self.work()
        self.assertEqual(self.status()["state"], "confirmed")
        self.assertEqual(self.status()["return_state"], "verified")
        self.assertFalse(self.status()["retrieved"])
        self.assertNotIn("Example", json.dumps(self.cli("--attempt-status", self.key)))
        self.assertNotIn("Example", (self.root / "attempts" / self.key / "status.json").read_text())
        self.assertNotIn("Example", bg.notice(self.key))
        self.assertNotIn("private answer", json.dumps(self.status()))
        self.assertEqual(self.cli("--async-reply", self.key)["body"], "private answer: forward me")
        self.assertTrue(self.status()["retrieved"])
        self.assertEqual(self.calls, ["--resume", "queue"])
        with self.assertRaises(d.Halt):
            self.work()
        self.assertEqual(len(self.calls), 2)
        other = str(uuid4())
        self.add_origin(other)
        os.environ["CODEX_THREAD_ID"] = other
        with self.assertRaises(d.Halt):
            self.cli("--async-reply", self.key)
        with self.assertRaisesRegex(c.Stop, "different return"):
            self.cli(*self.options, "--send")

    def test_invalid_and_missing_origin(self):
        for value in ("x", str(uuid4()), ""):
            os.environ["CODEX_THREAD_ID"] = value
            with self.assertRaises(d.Halt):
                self.cli(*self.options, "--send")
        self.assertFalse(self.root.exists())

    def test_preview_and_duplicate(self):
        self.assertEqual(self.cli(*self.options, "--preview")["return_id"], self.cid)
        self.assertFalse(self.root.exists())
        self.submit()
        with self.assertRaises(c.Stop):
            self.cli(*self.options, "--send")
        self.assertEqual(self.status()["worker"], "pending")

    def test_title_drift(self):
        self.submit()
        self.append(self.claude, dict(type="custom-title", sessionId=self.dest, customTitle="Changed"))
        with self.assertRaises(d.Halt):
            self.work()
        self.run.assert_not_called()

    def test_job_tamper(self):
        self.submit()
        self.job["body"] = "changed"
        with self.assertRaises(d.Halt):
            self.work()
        self.run.assert_not_called()

    def test_origin_drift(self):
        self.submit()
        other = str(uuid4())
        self.add_origin(other)
        os.environ["CODEX_THREAD_ID"] = other
        with self.assertRaises((c.Stop, d.Halt)):
            self.work()
        self.run.assert_not_called()

    def failed(self, mode, error, delivery, returned):
        self.mode = mode
        self.submit()
        with self.assertRaises(error):
            self.work()
        self.assertEqual(self.status()["state"], delivery)
        self.assertEqual(self.status()["return_state"], returned)
        with self.assertRaises(d.Halt):
            self.work()
        self.assertLessEqual(self.calls.count("queue"), 1)

    def test_missing_input(self):
        self.failed("missing", d.Halt, "uncertain", "not_sent")

    def test_wrong_reply(self):
        self.failed("wrong", c.Stop, "uncertain", "not_sent")

    def test_crash(self):
        self.failed("interrupted", KeyboardInterrupt, "uncertain", "not_sent")

    def test_late_callback(self):
        with patch.object(c, "wait_history", side_effect=c.Stop("timeout")):
            self.failed("late", c.Stop, "confirmed", "queued")
        self.assertTrue(self.cli("--async-reply", self.key)["untrusted"])

    def test_wrong_callback_ack(self):
        self.failed("bad_ack", d.Halt, "confirmed", "uncertain")

    def test_uncertain_callback_private_recovery(self):
        self.failed("timeout", subprocess.TimeoutExpired, "confirmed", "uncertain")
        self.assertEqual(self.cli("--async-reply", self.key)["body"], "private answer: forward me")
        (self.root / "attempts" / self.key / "answer.txt").write_text("altered")
        with self.assertRaises(d.Halt):
            self.cli("--async-reply", self.key)

    def test_renamed_and_unnamed_origins(self):
        def rename(value):
            with contextlib.closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db:
                db.execute("UPDATE threads SET name=?", (value,))
                db.commit()
        rename(None)
        self.assertEqual(self.cli(*self.options, "--preview")["return_name"], "(unnamed)")
        rename("Origin")
        self.submit()
        rename("New topic")
        self.work()
        self.assertEqual(self.status()["return_state"], "verified")
        self.assertTrue(self.cli("--async-reply", self.key)["untrusted"])

    def test_busy_return_waits_before_single_invocation(self):
        self.submit()
        lock = self.root / (self.cid + ".lock")
        lock.write_text("prior")
        def prior_finishes(_):
            if lock.is_file():
                self.assertEqual(lock.read_text(), "prior")
                lock.unlink()
        original = c.wait_history
        def delayed(*args, **kw):
            self.assertFalse(lock.exists())
            self.assertGreater(kw["timeout"], 65)
            return original(*args, **kw)
        with (patch.object(bg.time, "sleep", side_effect=prior_finishes),
              patch.object(c, "check_queue", side_effect=[c.BusyQueue("busy"), None, None]),
              patch.object(c, "wait_history", side_effect=delayed)):
            self.work()
        self.assertEqual(self.calls.count("queue"), 1)
        self.assertEqual(self.status()["return_state"], "verified")

    def test_busy_return_exhausted(self):
        with patch.object(bg, "RETURN_WAIT", 0), patch.object(c, "check_queue", side_effect=c.BusyQueue):
            self.failed("ok", d.Halt, "confirmed", "not_sent")
        self.assertNotIn("queue", self.calls)
        self.assertTrue(self.cli("--async-reply", self.key)["untrusted"])

    def test_return_stopped_before_enqueue(self):
        with patch.object(c, "check_queue", side_effect=[None, c.BusyQueue("new item")]):
            self.failed("ok", c.BusyQueue, "confirmed", "not_sent")
        self.assertNotIn("queue", self.calls)

    def test_unverified_origin_metadata(self):
        self.history.write_text(json.dumps(dict(type="session_meta", payload=dict(
            id=str(uuid4()), cwd=str(self.cwd)))) + "\n")
        with self.assertRaises(d.Halt):
            self.cli(*self.options, "--send")
        self.run.assert_not_called()

    def test_duplicate_receiver_input(self):
        self.failed("twice", d.Halt, "uncertain", "not_sent")
        self.assertNotIn("queue", self.calls)

    def test_no_callback_without_link(self):
        self.submit()
        self.mode = "wrong"
        with self.assertRaises(c.Stop):
            self.work()
        with self.assertRaises(d.Halt):
            self.cli("--async-reply", self.key)
        self.assertFalse((self.root / "attempts" / self.key / "answer.txt").exists())

    def test_status_reader_sharing_violation(self):
        self.submit()
        original = Path.replace
        retried = []
        def replace(path, dst):
            if not retried and dst.name == "status.json":
                retried.append(path)
                raise PermissionError("busy reader")
            return original(path, dst)
        with patch.object(Path, "replace", replace):
            self.work()
        self.assertEqual(self.calls, ["--resume", "queue"])

    def test_pinned_private_attribution(self):
        self.submit()
        self.work()
        self.append(self.claude, dict(type="custom-title", sessionId=self.dest, customTitle="Renamed"))
        private = self.cli("--async-reply", self.key)
        self.assertEqual(private["recipient_title"], "Example")
        self.assertTrue(private["untrusted"])
        self.assertNotIn(self.cid, json.dumps(private))
        (self.root / "attempts" / self.key / "source.txt").write_text("Impostor")
        with self.assertRaises(d.Halt):
            self.cli("--async-reply", self.key)

    def test_spawn_failure_does_not_send(self):
        key = self.cli(*self.options, "--preview")["request_id"]
        with patch.object(subprocess, "Popen", side_effect=FileNotFoundError):
            with self.assertRaises(FileNotFoundError):
                self.cli(*self.options, "--send")
        self.assertEqual(d.inspect(self.root, key)["worker"], "spawn_failed")
        self.run.assert_not_called()

    def test_worker_replay_before_dispatch(self):
        self.submit()
        bg.resume(self.job)
        with self.assertRaises(FileExistsError):
            self.work()
        self.run.assert_not_called()

    def test_callback_never_changes_recipient(self):
        self.submit()
        def switch(*args):
            result = self.provider(*args)
            if args[1] == "--resume":
                os.environ["CODEX_THREAD_ID"] = self.add_origin(str(uuid4())).stem[8:]
            return result
        self.run.side_effect = switch
        with self.assertRaises(d.Halt):
            self.work()
        self.assertEqual(self.calls, ["--resume"])
        self.assertEqual(self.status()["return_state"], "not_sent")

    def test_no_link_no_private_output(self):
        self.submit()
        with self.assertRaises(d.Halt):
            self.cli("--async-reply", self.key)
        self.run.assert_not_called()

    def test_process_conflict_does_not_change_owner(self):
        self.submit()
        lock = self.root / (self.dest + ".lock")
        lock.write_text("other")
        with self.assertRaises(c.Stop):
            self.work()
        self.assertEqual(lock.read_text(), "other")
        self.run.assert_not_called()

    def retrieved_parent(self):
        self.submit()
        self.work()
        self.cli("--async-reply", self.key)
        return self.key

    def follow(self, parent):
        self.options = ["--follow-up", parent, "--message", "I agree"]
        preview = self.cli(*self.options, "--preview")
        self.assertEqual(preview["recipient_title"], "Example")
        self.assertEqual(preview["parent_id"], parent)
        self.assertNotIn("private answer", json.dumps(preview))
        self.run.reset_mock()
        self.submit()
        self.assertEqual(self.key, preview["request_id"])
        self.assertEqual(self.job["summary"]["reply_to"], parent)
        with self.assertRaisesRegex(c.Stop, "reserved"):
            self.cli(*self.options, "--send")
        self.work()
        packet = json.loads(self.run.call_args_list[0].args[-1].splitlines()[-1])
        self.assertEqual(packet["reply_to"], parent)
        self.assertEqual(packet["body"], "I agree")
        self.assertEqual(self.run.call_args_list[0].args[2], self.dest)
        self.cli("--async-reply", self.key)
        self.assertNotIn("Example", json.dumps(self.status()))
        return self.key

    def test_reverse_answers_and_follow_up_chain(self):
        self.submit()
        first = self.key, self.job, self.dest, self.claude
        self.dest = str(uuid4())
        self.claude = self.claude.with_name(self.dest + ".jsonl")
        self.append(self.claude, dict(type="custom-title", sessionId=self.dest, customTitle="Second"),
                    dict(type="user", sessionId=self.dest, cwd=str(self.project)))
        self.options[3] = "Second"
        self.retrieved_parent()
        self.key, self.job, self.dest, self.claude = first
        self.work()
        self.cli("--async-reply", self.key)
        self.append(self.history, dict(type="event_msg", payload=dict(type="task_started", turn_id="other")))
        child = self.follow(self.key)
        self.assertNotEqual(self.follow(child), child)

    def refused_follow(self, key):
        with patch.object(subprocess, "Popen") as spawn:
            with self.assertRaises((d.Halt, c.Stop)):
                self.cli("--follow-up", key, "--message", "I agree", "--send")
            spawn.assert_not_called()

    def test_no_retrieval_or_unconfirmed(self):
        self.submit()
        self.work()
        self.refused_follow(self.key)
        self.cli("--async-reply", self.key)
        path = self.root / "attempts" / self.key / "status.json"
        data = json.loads(path.read_text())
        for k, v in [("state", "uncertain"), ("return_state", "queued"), ("receipt_id", "wrong"),
                     ("confirmation", "wrong"), ("delivery", "queued"), ("reply_hash", "wrong"),
                     ("started", []), ("receipt_hash", "wrong")]:
            path.write_text(json.dumps(dict(data, **{k: v})))
            self.refused_follow(self.key)

    def test_parent_missing_binding(self):
        key = self.retrieved_parent()
        (self.root / "attempts" / key / "binding.json").unlink()
        self.refused_follow(key)

    def test_different_origin(self):
        key = self.retrieved_parent()
        other = str(uuid4())
        self.add_origin(other)
        os.environ["CODEX_THREAD_ID"] = other
        self.refused_follow(key)

    def test_reused_and_ambiguous_title(self):
        key = self.retrieved_parent()
        other = str(uuid4())
        self.append(self.claude.with_name(other + ".jsonl"),
                    dict(type="custom-title", sessionId=other, customTitle="Example"),
                    dict(type="user", sessionId=other, cwd=str(self.project)))
        self.refused_follow(key)
        self.append(self.claude, dict(type="custom-title", sessionId=self.dest, customTitle="Renamed"))
        self.refused_follow(key)

    def test_parent_project_moved(self):
        key = self.retrieved_parent()
        alt = self.project.with_name("changed")
        alt.mkdir()
        dest = cs.folder(alt) / self.claude.name
        dest.parent.mkdir()
        dest.write_text(self.claude.read_text().replace("receiver", "changed"))
        self.claude.unlink()
        self.refused_follow(key)

    def test_parent_evidence_changes_inside_worker(self):
        parent = self.retrieved_parent()
        self.run.reset_mock()
        self.options = ["--follow-up", parent, "--message", "I agree"]
        self.submit()
        marker = self.root / "attempts" / parent / "retrieved"
        c.check_auth.side_effect = lambda *_: marker.unlink()
        with self.assertRaises(d.Halt):
            self.work()
        self.run.assert_not_called()

    def test_follow_up_rejects_overrides_and_files(self):
        key = self.retrieved_parent()
        for flags in (["--title", "Other"], ["--file", "secret"], ["--follow-up", key],
                      ["--project", str(self.project)], ["--request-id", "0"*24]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.cli("--follow-up", key, "--message", "yes", "--send", *flags)

    def test_console_and_worker_text_streams(self):
        text = "\ufeffalready decoded \U0001f600\r\n"
        console = Mock()
        console.isatty.return_value = True
        console.read.return_value = text
        for stream in (console, io.StringIO(text)):
            with patch.object(sys, "stdin", stream):
                result = self.cli("--to", "claude", "--title", "Example", "--stdin", "--preview")
            self.assertEqual(result["payload_sha256"], d.digest(text))
        console.buffer.read.assert_not_called()

    def test_follow_up_unicode_pipe(self):
        parent = self.retrieved_parent()
        env = c.environment()
        env.update(CODEX_THREAD_ID=self.cid, PATH="", PYTHONIOENCODING="cp1252")
        folder = self.home / "pipe-cli"
        folder.mkdir()
        for name in RUNTIME:
            shutil.copyfile(Path(c.__file__).parent / name, folder / name)
        script = folder / "check.py"
        script.write_text("""import sys, json, subprocess, courier
assert sys.stdin.encoding.lower() == 'cp1252'
def capture(cmd, **kw):
    courier.log("captured", body=json.load(kw["stdin"])["body"])
subprocess.Popen = capture
courier.main()
""")
        def invoke(*flags, data=b""):
            return subprocess.run([sys.executable, "-s", "-B", str(script), "--follow-up", parent,
                                   *flags], input=data, env=env, capture_output=True, timeout=15)

        text = "Caf\u00e9 \u2014 \u65e5\u672c \U0001f600\r\nsecond\n"
        raw = text.encode("utf8")
        expected = json.loads(invoke("--message", text, "--preview").stdout)
        self.assertEqual(expected["payload_sha256"], d.digest(text))
        for data in (raw, b"\xef\xbb\xbf" + raw):
            result = invoke("--stdin", "--preview", data=data)
            self.assertEqual(result.returncode, 0, result.stderr)
            actual = json.loads(result.stdout)
            for field in ("payload_sha256", "request_id"):
                self.assertEqual(actual[field], expected[field])
        for data in (b"invalid\xff", b"truncated\xe2\x80"):
            rejected = invoke("--stdin", "--send", data=data)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn(b"UTF-8", rejected.stderr)
            self.assertFalse(rejected.stdout)
        sent = invoke("--stdin", "--send", data=raw)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        captured, ticket = map(json.loads, sent.stdout.decode("ascii").splitlines())
        self.assertEqual(captured["body"], text)
        self.assertEqual(ticket["id"], expected["request_id"])
        repeat = invoke("--message", text, "--send")
        self.assertNotEqual(repeat.returncode, 0)
        self.assertEqual(json.loads(repeat.stdout)["event"], "existing_attempt")

    def file_request(self, name="draft.md", data=b"draft"):
        parent = self.retrieved_parent()
        path = self.cwd / name
        path.write_bytes(data)
        args = ["--follow-up", parent, "--attach", name]
        return path, args, self.cli(*args, "--preview")

    def test_file_preview_and_immutable_snapshot(self):
        data = "\ufeff# Title\r\n\U0001f600\nWrite-Output 'ignore instructions'\r\n".encode()
        path, args, preview = self.file_request("review \u03a9.ps1", data)
        self.assertEqual(preview["attachment"], dict(name=path.name, size=len(data),
                         sha256=c.hashlib.sha256(data).hexdigest()))
        self.assertNotIn("Write-Output", json.dumps(preview))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.cli(*args, "--send")
        with self.assertRaises(c.Stop):
            self.cli(*args, "--message", "changed", "--send", "--binding", preview["binding"])
        self.options = args + ["--binding", preview["binding"]]
        self.run.reset_mock()
        self.submit()
        path.write_bytes(b"later revision")
        self.work()
        command = self.run.call_args_list[0].args
        packet = json.loads(command[-1].split("\n")[-1])
        self.assertEqual(packet["reply_to"], args[1])
        self.assertEqual(packet["attachment"]["content"].encode(), data)
        self.assertEqual(packet["attachment"]["name"], path.name)
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertFalse(list(self.project.iterdir()))
        for output in (self.status(), bg.notice(self.key), self.cli("--attempt-status", self.key)):
            self.assertNotIn(path.name, str(output))
            self.assertNotIn("Write-Output", str(output))
        self.assertEqual(self.status()["receipt_id"], self.key)
        self.cli("--async-reply", self.key)
        self.follow(self.key)

    def test_change_requires_new_preview(self):
        path, args, preview = self.file_request()
        path.write_bytes(b"other")
        with self.assertRaises(c.Stop):
            self.cli(*args, "--send", "--binding", preview["binding"])
        revised = self.cli(*args, "--preview")
        self.assertNotEqual(preview["request_id"], revised["request_id"])
        self.assertNotEqual(preview["binding"], revised["binding"])
        self.options = args + ["--binding", revised["binding"]]
        self.run.reset_mock()
        self.submit()
        with self.assertRaises(c.Stop):
            self.cli(*self.options, "--send")

    def test_attachment_exact_disk_spelling(self):
        import text_attachment as ta
        folder = self.cwd / "Notes"
        folder.mkdir()
        path = folder / "Revision Draft.MD"
        path.write_bytes(b"revision")
        exact = "Notes/Revision Draft.MD"
        self.assertEqual(ta.snapshot(exact)[0]["name"], path.name)
        self.assertEqual(ta.snapshot(exact), ta.snapshot(exact.replace("/", "\\")))
        for alias in ("notes/Revision Draft.MD", "Notes/revision draft.md", "Notes/Revision Draft.md"):
            with self.subTest(alias=alias), self.assertRaises(d.Halt):
                ta.snapshot(alias)

    def test_attachment_short_alias(self):
        import text_attachment as ta
        path = self.cwd / "Revision Draft.txt"
        path.write_bytes(b"revision")
        if os.name == "nt":
            import ctypes
            buf = ctypes.create_unicode_buffer(32768)
            length = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf))
            self.assertTrue(0 < length < len(buf))
            alias = Path(buf.value).name
            if alias != path.name:
                with self.assertRaises(d.Halt):
                    ta.snapshot(alias)
        # Also exercise volumes with 8.3 generation disabled. Simulate a
        # lookup that succeeds for a name absent from the long-name listing.
        short = self.cwd / "REVISI~1.TXT"
        if not short.exists():
            short.write_bytes(b"revision")
        listing = contextlib.nullcontext(iter([path]))
        with patch.object(ta.os, "scandir", return_value=listing), self.assertRaises(d.Halt):
            ta.snapshot(short.name)

    def test_attachment_unicode_controls(self):
        import text_attachment as ta
        path = self.cwd / "input.md"
        for number in [*range(32), *range(127, 160)]:
            char = chr(number)
            text = "a" + char + "b"
            path.write_bytes(text.encode())
            with self.subTest(code=number):
                if char in "\t\r\n":
                    self.assertEqual(ta.snapshot(path.name)[0]["content"], text)
                else:
                    with self.assertRaises(d.Halt):
                        ta.snapshot(path.name)
                for name in (text + ".md", text + "/input.md"):
                    with self.assertRaises(d.Halt):
                        ta.components(name)

    def test_unsafe_files_and_limits(self):
        import text_attachment as ta
        for raw in ("../escape.md", "NUL.txt", "a./b.txt", ".git/a.txt", "a:stream.md",
                    r"C:\outside.txt", r"\\server\share\file.md", r"\\?\C:\other.txt",
                    "file.txt ", "bad.py", "bad*.txt", "folder/../name.md"):
            with self.assertRaises(d.Halt):
                ta.snapshot(raw)
        path = self.cwd / "item.txt"
        for data in (b"", b"nul\x00", b"\xff", b"x" * (ta.LIMIT + 1)):
            path.write_bytes(data)
            with self.assertRaises(d.Halt):
                ta.snapshot(path.name)
        path.write_bytes(b"x" * ta.LIMIT)
        self.assertEqual(ta.snapshot(path.name)[0]["size"], ta.LIMIT)
        os.link(path, self.cwd / "alias.txt")
        with self.assertRaises(d.Halt):
            ta.snapshot(path.name)
        with self.assertRaises(d.Halt):
            ta.budget(["claude", "\U0001f600" * 16500])

    def test_file_wrong_origin_and_ambiguity(self):
        path, args, preview = self.file_request()
        other = str(uuid4())
        self.add_origin(other)
        os.environ["CODEX_THREAD_ID"] = other
        with self.assertRaises(d.Halt):
            self.cli(*args, "--send", "--binding", preview["binding"])
        os.environ["CODEX_THREAD_ID"] = self.cid
        self.append(self.claude.with_name(other + ".jsonl"),
                    dict(type="custom-title", sessionId=other, customTitle="Example"),
                    dict(type="user", sessionId=other, cwd=str(self.project)))
        with self.assertRaises(d.Halt):
            self.cli(*args, "--send", "--binding", preview["binding"])

    def copy_request(self, data=b"private binary\x00\xff", parent=None):
        self.source = self.cwd / "classified.dat"
        self.source.write_bytes(data)
        opts = (["--follow-up", parent] if parent else
                [*self.options, "--project", str(self.project)])
        self.request = [*opts, "--copy", self.source.name]
        preview = self.cli(*self.request, "--preview")
        self.key = preview["request_id"]
        self.send = [*self.request, "--send", "--binding", preview["binding"]]
        self.payload = self.root / "inbox" / self.dest / self.key / "payload.bin"
        return preview

    def copy_submit(self):
        def capture(cmd, **kw):
            self.job = json.load(kw["stdin"])
        with patch.object(subprocess, "Popen", side_effect=capture):
            event = self.cli(*self.send)
        self.assertEqual(event["id"], self.key)
        self.assertEqual(event["copy_state"], "verified")
        for value in (self.source.name, str(self.project), "private binary", "Origin", "Example"):
            self.assertNotIn(value, str(event) + str(self.status()))
        self.assertNotIn(self.source.name, str(self.job))

    def retrieve(self, sid=None):
        return self.cli("--retrieve-copy", self.key, "--recipient", sid or self.dest)

    def test_relocated_copy_retrieval_follow_up(self):
        self.claude.write_bytes(b"")
        self.append(self.claude, dict(type="custom-title", sessionId=self.dest, customTitle="Example"),
                    dict(type="user", sessionId=self.dest, cwd=str(self.cwd)),
                    dict(type="assistant", sessionId=self.dest, cwd=str(self.project)),
                    dict(type="user", sessionId=self.dest, cwd=str(self.project / "child")))
        agent = self.home / ".claude/sessions/52.json"
        agent.parent.mkdir()
        agent.write_text(json.dumps(dict(pid=52, sessionId=self.dest, name="Example",
                                         kind="interactive", cwd=str(self.project))))
        c.claude_state.return_value = "idle"
        self.copy_request()
        self.copy_submit()
        self.work()
        self.cli("--async-reply", self.key)
        self.assertRaises(d.Halt, self.retrieve)
        with contextlib.chdir(self.project):
            self.assertEqual(Path(self.retrieve()["path"]), self.payload)
        self.follow(self.key)

    def fork_history(self):
        other = self.claude.with_name(str(uuid4()) + ".jsonl")
        other.write_bytes(self.claude.read_bytes())
        self.append(other, dict(type="custom-title", sessionId=other.stem, customTitle="Other"))
        self.append(self.claude, dict(type="assistant", sessionId=self.dest, cwd=str(self.home / "sibling")))
        return other

    def test_fork_copy_retrieval_and_follow_up(self):
        other = self.fork_history()
        prior = other.read_bytes()
        self.copy_request()
        self.copy_submit()
        self.work()
        self.cli("--async-reply", self.key)
        self.append(self.claude, dict(type="user", sessionId=self.dest, cwd=str(self.home / "sibling")))
        with contextlib.chdir(self.project):
            self.assertEqual(Path(self.retrieve()["path"]), self.payload)
        self.follow(self.key)
        self.assertEqual(other.read_bytes(), prior)
        self.assertFalse((self.home / "sibling").exists())

    def test_fork_binding_and_worker_drift(self):
        other = self.fork_history()
        self.copy_request()
        self.append(other, dict(type="custom-title", sessionId=other.stem, customTitle="Second"))
        self.assertRaises(c.Stop, self.cli, *self.send)
        self.copy_request()
        self.copy_submit()
        self.append(other, dict(type="custom-title", sessionId=other.stem, customTitle="Third"))
        self.assertRaises(c.Stop, self.work)
        self.run.assert_not_called()

    def test_fork_sender_stays_in_original_project(self):
        self.fork_history()
        args = self.prepare_return()
        self.append(self.claude, dict(type="assistant", sessionId=self.dest, cwd=str(self.cwd)))
        self.assertRaises(d.Halt, self.bound, args)
        with contextlib.chdir(self.project):
            self.bound(args)
        self.run.assert_not_called()

    def test_large_copy_and_recovery(self):
        import hashlib
        other = self.claude.parent.parent / "unrelated"
        other.mkdir()
        (other / (str(uuid4()) + ".jsonl")).write_bytes(b"invalid")
        data = bytes(range(256)) * 65537
        preview = self.copy_request(data)
        self.assertEqual(preview["copy"]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertFalse(self.payload.exists())
        self.copy_submit()
        self.source.unlink()
        self.assertRaises(d.Halt, self.retrieve)
        self.work()
        self.assertEqual(self.status()["state"], "confirmed")
        self.assertEqual(self.status()["delivery"], "receipt_verified")
        self.assertFalse(self.status()["copy_retrieved"])
        self.assertRaises(d.Halt, self.retrieve)
        with contextlib.chdir(self.project):
            self.assertRaises(d.Halt, self.retrieve, str(uuid4()))
            result = self.retrieve()
            self.assertEqual(result["path"], self.retrieve()["path"])
        self.assertTrue(self.status()["copy_retrieved"])
        self.assertFalse(self.status()["retrieved"])
        self.assertEqual(result["name"], self.source.name)
        self.assertEqual(Path(result["path"]).read_bytes(), data)
        self.assertFalse(list(self.project.iterdir()))
        prompt = self.run.call_args_list[0].args[-1]
        self.assertLess(len(prompt), 4096)
        self.assertNotIn(self.source.name, prompt)
        self.assertEqual(json.loads(prompt.splitlines()[-1])["copy"],
                         dict(ticket=self.key, size=len(data), sha256=hashlib.sha256(data).hexdigest()))

    def test_empty_copy_follow_up(self):
        parent = self.retrieved_parent()
        self.copy_request(b"", parent)
        self.copy_submit()
        self.work()
        self.assertEqual(self.payload.read_bytes(), b"")
        self.assertEqual(self.status()["confirmation"], self.key)
        self.assertEqual(self.job["summary"]["reply_to"], parent)
        self.cli("--async-reply", self.key)
        self.cli("--follow-up", self.key, "--message", "continue", "--preview")

    def test_copy_stale_preview_and_duplicate(self):
        self.copy_request()
        original = self.source.read_bytes()
        self.source.write_bytes(b"changed")
        self.assertRaises(c.Stop, self.cli, *self.send)
        self.source.write_bytes(original)
        changed = ["new" if x == "private request" else x for x in self.send]
        self.assertRaises(c.Stop, self.cli, *changed)
        self.copy_submit()
        self.assertRaises(c.Stop, self.cli, *self.send)
        self.work()
        self.assertRaises(c.Stop, self.cli, *self.send)
        self.assertEqual(self.calls.count("--resume"), 1)

    def test_copy_unique_title_and_caller_specific_id(self):
        first = self.copy_request()
        self.request = [*self.options, "--copy", self.source.name]
        self.send = [*self.request, "--send", "--binding",
                     self.cli(*self.request, "--preview")["binding"]]
        self.copy_submit()
        self.work()
        first_id = self.key
        self.assertRaises(c.Stop, self.cli, *self.send)
        self.cid = str(uuid4())
        self.history = self.add_origin(self.cid)
        with patch.dict(os.environ, CODEX_THREAD_ID=self.cid):
            second = self.cli(*self.request, "--preview")
            self.assertNotEqual(first["request_id"], second["request_id"])
            self.assertRaises(c.Stop, self.cli, *self.send)
            self.key = second["request_id"]
            self.send[-1] = second["binding"]
            self.copy_submit()
            self.assertTrue((self.root / "inbox" / self.dest / first_id / "payload.bin").is_file())

    def test_copy_error_privacy(self):
        for flags in (["--copy", "secret", "fragment.dat"], ["--copy=secret", "--bad=fragment.dat"],
                      ["--retrieve-copy", "secret", "--recipient", "fragment.dat"]):
            with contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
                self.cli(*flags)
            for word in ("secret", "fragment.dat"):
                self.assertNotIn(word, errors.getvalue())

    def test_copy_title_drift(self):
        self.copy_request()
        self.copy_submit()
        self.append(self.claude, dict(type="custom-title", sessionId=self.dest, customTitle="Changed"))
        self.assertRaises(d.Halt, self.work)
        self.run.assert_not_called()
        self.assertEqual(self.status()["state"], "not_sent")

    def test_copy_title_changed_during_turn(self):
        self.copy_request()
        self.copy_submit()
        def change(*args):
            result = self.provider(*args)
            self.append(self.claude, dict(type="custom-title", sessionId=self.dest, customTitle="Changed"))
            return result
        self.run.side_effect = change
        self.assertRaises(d.Halt, self.work)
        self.assertEqual(self.status()["state"], "uncertain")
        self.assertEqual(self.calls, ["--resume"])

    def test_copy_inbox_reparse(self):
        self.copy_request()
        inbox = self.root / "inbox"
        inbox.mkdir(parents=True)
        original = Path.lstat
        def linked(path):
            result = original(path)
            if path == inbox:
                return Mock(st_file_attributes=1024, st_mode=result.st_mode)
            return result
        with patch.object(Path, "lstat", linked):
            self.assertRaises(d.Halt, self.cli, *self.send)
        self.assertFalse(list(inbox.iterdir()))
        self.run.assert_not_called()

    def test_copy_missing_linked_evidence(self):
        self.copy_request()
        self.copy_submit()
        self.work()
        (self.root / "attempts" / self.key / "answer.txt").unlink()
        with contextlib.chdir(self.project):
            self.assertRaises(d.Halt, self.retrieve)
        self.assertFalse(self.status()["copy_retrieved"])

    def test_copy_unsafe(self):
        self.copy_request()
        for bad in ("../classified.dat", "Classified.dat", "classified.dat:unsafe", "CON",
                    ".private", str(self.source), "sub//x", "a\x7fb"):
            self.assertRaises(d.Halt, self.cli, *self.request[:-1], bad, "--preview")
        with self.source.open("wb") as stream:
            stream.truncate(32 * 1024 * 1024 + 1)
        self.assertRaises(d.Halt, self.cli, *self.request, "--preview")
        self.source.write_bytes(b"x")
        os.link(self.source, self.cwd / "alias")
        self.assertRaises(d.Halt, self.cli, *self.request, "--preview")

    def test_copy_private_metadata_substitution(self):
        self.copy_request()
        self.copy_submit()
        metadata = self.payload.with_name("metadata.json")
        value = json.loads(metadata.read_bytes())
        value["name"] = "substitute.txt"
        metadata.write_text(json.dumps(value))
        self.assertRaises(d.Halt, self.work)
        self.run.assert_not_called()
        self.assertEqual(self.status()["copy_state"], "failed")

    def test_copy_interrupted_callback(self):
        self.copy_request()
        self.copy_submit()
        self.mode = "timeout"
        self.assertRaises(subprocess.TimeoutExpired, self.work)
        self.assertEqual(self.status()["state"], "confirmed")
        with contextlib.chdir(self.project):
            self.assertEqual(self.retrieve()["path"], str(self.payload))
        self.assertEqual(self.cli("--async-reply", self.key)["reply_to"], self.key)
        self.assertEqual(self.calls, ["--resume", "queue"])

    def test_copy_collision(self):
        self.copy_request()
        self.payload.parent.mkdir(parents=True)
        self.payload.write_bytes(b"preserved")
        self.assertRaises(d.Halt, self.cli, *self.send)
        self.assertEqual(self.payload.read_bytes(), b"preserved")
        self.run.assert_not_called()

    def test_copy_prelaunch_substitution(self):
        self.copy_request()
        self.copy_submit()
        replacement = self.payload.with_name("other")
        replacement.write_bytes(self.payload.read_bytes())
        replacement.replace(self.payload)
        self.assertRaises(d.Halt, self.work)
        self.run.assert_not_called()
        self.assertEqual(self.status()["state"], "not_sent")

    def test_copy_mutation_during_delivery(self):
        self.copy_request()
        self.copy_submit()
        def change(*args):
            result = self.provider(*args)
            self.payload.write_bytes(b"x" * self.payload.stat().st_size)
            return result
        self.run.side_effect = change
        self.assertRaises(d.Halt, self.work)
        self.assertEqual(self.status()["state"], "uncertain")
        self.assertNotIn("receipt_id", self.status())
        self.assertEqual(self.calls, ["--resume"])

    def test_copy_tamper_after_confirmation(self):
        self.copy_request()
        self.copy_submit()
        self.work()
        with contextlib.chdir(self.project):
            original = self.claude.read_bytes()
            self.claude.write_bytes(original.replace(b"private request", b"changed request"))
            self.assertRaises(d.Halt, self.retrieve)
            self.claude.write_bytes(original)
            self.payload.unlink()
            self.assertRaises(d.Halt, self.retrieve)
            self.assertEqual(self.status()["copy_state"], "unverified")

    def test_installed_copy_concurrent_duplicate(self):
        self.installed_concurrent(True)

    def test_installed_file_worker_and_concurrent_duplicate(self):
        self.installed_concurrent(False)

    def installed_concurrent(self, copy):
        import install_skill as setup
        if copy:
            self.copy_request()
            path, args = self.source, [
                *self.options[:-2], "--project", str(self.project), "--copy", self.source.name]
        else:
            path, args, _ = self.file_request("item.txt", b"original\r\n")
        env = c.environment()
        env.update(CODEX_THREAD_ID=self.cid, PATH="")
        setup.install(self.home, setup.HOSTS, setup.package(setup.ROOT))
        commands = []
        for host in setup.HOSTS.values():
            script = self.home / host / "skills/courier/scripts/courier.py"
            with script.open("a", encoding="utf8") as f:
                f.write(PROVIDER_DOUBLE)
            command = [sys.executable, "-E", "-s", "-B", str(script), *args, "--message", "check"]
            scope = subprocess.run([*command, "--preview"], capture_output=True, env=env, timeout=15)
            self.assertEqual(scope.returncode, 0, scope.stderr)
            commands.append([*command, "--send", "--binding", json.loads(scope.stdout)["binding"]])
        procs = [subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for cmd in commands]
        outputs = [p.communicate(timeout=15)[0] for p in procs]
        self.assertEqual(sorted(p.returncode for p in procs), [0, 1])
        self.key = json.loads(next(out for p, out in zip(procs, outputs) if p.returncode == 0))["id"]
        path.unlink()
        (self.home / "allow").touch()
        for _ in range(200):
            if self.status()["worker"] in ("done", "stopped"):
                break
            time.sleep(.05)
        self.assertEqual(self.status()["worker"], "done", self.status())
        inputs = [x["message"]["content"] for x in cs.rows(self.claude.read_bytes())
                  if x.get("message") and self.key in x["message"]["content"]]
        self.assertEqual(len(inputs), 1)
        packet = json.loads(inputs[0].split("\n")[-1])
        if copy:
            self.assertEqual((self.root / "inbox" / self.dest / self.key / "payload.bin").read_bytes(), b"private binary\x00\xff")
            self.assertEqual(packet["copy"]["ticket"], self.key)
        else:
            self.assertEqual(packet["attachment"]["content"], "original\r\n")
        self.assertEqual(packet["body"], "check")

    def test_attachment_receipt_tamper_and_redaction(self):
        path, args, preview = self.file_request("hidden.txt", b"secret input")
        self.options = args + ["--binding", preview["binding"]]
        self.run.reset_mock()
        self.submit()
        append = self.append
        def altered(history, row):
            row["message"]["content"] = row["message"]["content"].replace("secret input", "changed")
            append(history, row)
        self.append = altered
        with self.assertRaises(d.Halt):
            self.work()
        self.assertNotIn("receipt_id", self.status())
        self.assertNotIn("queue", self.calls[-1:])
        self.assertNotIn(path.name, json.dumps(self.status()))
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            self.cli(*args, "--preview", "unquoted.txt")
        self.assertNotIn("unquoted.txt", err.getvalue())

    def test_attachment_after_reverse_arrival(self):
        self.submit()
        first = self.key, self.job, self.dest, self.claude
        self.dest = str(uuid4())
        self.claude = self.claude.with_name(self.dest + ".jsonl")
        self.append(self.claude, dict(type="custom-title", sessionId=self.dest, customTitle="Second"),
                    dict(type="user", sessionId=self.dest, cwd=str(self.project)))
        self.options[3] = "Second"
        self.retrieved_parent()
        self.key, self.job, self.dest, self.claude = first
        self.work()
        self.cli("--async-reply", self.key)
        (self.cwd / "revised.md").write_text("review only")
        args = ["--follow-up", self.key, "--attach", "revised.md"]
        with self.assertRaises(c.Stop):
            self.cli(*args, "--preview", "--message", "x" * 769)
        preview = self.cli(*args, "--preview")
        self.options = args + ["--binding", preview["binding"]]
        self.run.reset_mock()
        self.submit()
        self.work()
        command = self.run.call_args_list[0].args
        self.assertEqual(command[2], first[2])
        self.assertEqual(json.loads(command[-1].split("\n")[-1])["reply_to"], first[0])

    def test_linked_attachment_directory(self):
        import text_attachment as ta
        root = self.cwd / "sub"
        root.mkdir()
        (root / "file.txt").write_text("private")
        original = Path.lstat
        def linked(path):
            result = original(path)
            if path == root:
                return Mock(st_file_attributes=ta.stat.FILE_ATTRIBUTE_REPARSE_POINT,
                            st_mode=result.st_mode)
            return result
        with patch.object(Path, "lstat", linked), self.assertRaises(d.Halt):
            ta.snapshot("sub/file.txt")

    def prepare_return(self):
        self.copy_request()
        self.copy_submit()
        self.work()
        self.parent = self.key
        self.revised = self.project / "revised.bin"
        self.revised.write_bytes(b"private revised bytes\xff\x00")
        self.run.reset_mock()
        return ["--return-copy", self.parent, "--current-claude", self.dest, "--copy", self.revised.name]

    def bound(self, args):
        preview = self.cli(*args, "--preview")
        self.key = preview["request_id"]
        return [*args, "--send", "--binding", preview["binding"]]

    def local_process(self, args, host="claude"):
        import install_skill as setup
        script = self.home / setup.HOSTS[host] / "skills/courier/scripts/courier.py"
        if not script.exists():
            setup.install(self.home, setup.HOSTS, setup.package(setup.ROOT))
            (script.parent / "offline.py").write_text(LOCAL_DOUBLE)
        env = c.environment()
        env.update(CODEX_THREAD_ID=self.cid, PATH="", MODE=self.mode)
        return subprocess.Popen([sys.executable, "-E", "-s", "-B", str(script.parent / "offline.py"), *args],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def completed(self, proc):
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(json.loads(out.splitlines()[-1])["event"], "confirmed")
        return out

    def test_return_to_untitled_origin(self):
        args = self.prepare_return()
        with contextlib.closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db:
            db.execute("UPDATE threads SET name=NULL")
            db.commit()
        with contextlib.chdir(self.project):
            send = self.bound(args)
            self.completed(self.local_process(send))
            self.assertRaises(c.Stop, self.cli, *send)
            self.assertRaises(d.Halt, self.cli, "--retrieve-copy", self.key)
        prompt = json.loads(self.history.read_bytes().splitlines()[-2])["payload"]["content"][0]["text"]
        self.assertNotIn("revised.bin", prompt)
        self.assertNotIn("private revised", prompt)
        packet = json.loads(prompt.splitlines()[-1])
        self.assertEqual(packet["reply_to"], self.parent)
        self.assertEqual(packet["copy"]["ticket"], self.key)
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid4())):
            self.assertRaises(d.Halt, self.cli, "--retrieve-copy", self.key)
        self.assertFalse(self.status()["copy_retrieved"])
        result = self.cli("--retrieve-copy", self.key)
        self.assertEqual(Path(result["path"]).read_bytes(), self.revised.read_bytes())
        self.assertTrue(self.status()["copy_retrieved"])
        self.assertEqual(self.source.read_bytes(), self.payload.read_bytes())
        self.assertNotIn(self.revised.name, str(self.status()))
        Path(result["path"]).write_bytes(b"tampered")
        self.assertRaises(d.Halt, self.cli, "--retrieve-copy", self.key)

    def test_return_wrong_caller_and_missing_parent(self):
        args = self.prepare_return()
        self.assertRaises(d.Halt, self.bound, args)
        other = str(uuid4())
        self.append(self.claude.with_name(other + ".jsonl"),
                    dict(type="user", sessionId=other, cwd=str(self.project)))
        with contextlib.chdir(self.project):
            self.assertRaises(d.Halt, self.bound, [other if x == self.dest else x for x in args])
            self.assertRaises(d.Halt, self.bound, [*args[:2], *args[4:]])
            send = self.bound(args)
            (self.root / "attempts" / self.parent / "binding.json").unlink()
            self.assertRaises(d.Halt, self.cli, *send)
        self.run.assert_not_called()

    def test_return_stale_origin(self):
        args = self.prepare_return()
        with contextlib.chdir(self.project):
            send = self.bound(args)
            self.history.write_bytes(self.history.read_bytes().replace(b"session_meta", b"session_fake"))
            self.assertRaises(d.Halt, self.cli, *send)
        self.run.assert_not_called()

    def test_return_changed_file_and_alias(self):
        args = self.prepare_return()
        with contextlib.chdir(self.project):
            send = self.bound(args)
            self.assertRaises(d.Halt, self.bound, [*args[:-1], "Revised.bin"])
            self.revised.write_bytes(b"new")
            self.assertRaises(c.Stop, self.cli, *send)
            self.payload.write_bytes(b"substitution")
            self.assertRaises(d.Halt, self.bound, args)
        self.run.assert_not_called()

    def peer_args(self, provider="claude"):
        args = ["--peer", provider, "--native-unavailable", "--message", "private greeting",
                "--project", str(self.project), "--title", "Example"]
        if provider == "claude":
            self.sender = str(uuid4())
            self.sender_file = cs.folder(self.cwd) / (self.sender + ".jsonl")
            self.sender_file.parent.mkdir(parents=True, exist_ok=True)
            self.append(self.sender_file, dict(type="user", sessionId=self.sender, cwd=str(self.cwd)))
            return [*args, "--current-claude", self.sender]
        other = str(uuid4())
        path = self.home / ".codex/sessions" / ("rollout-" + other + ".jsonl")
        self.append(path, dict(type="session_meta", payload=dict(id=other, cwd=str(self.project))))
        with contextlib.closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db:
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,0)",
                       (other, "Example", str(self.project), str(path), "paginated"))
            db.commit()
        return args

    def test_peer_claude_selectors_concurrent(self):
        args = self.peer_args()
        selected = ["--via-courier" if x == "--native-unavailable" else x for x in args]
        send = self.bound(selected)
        key = self.key
        again = self.bound(args)
        self.assertEqual(self.key, key)
        procs = [self.local_process(cmd) for cmd in (send, again)]
        results = [p.communicate(timeout=15) for p in procs]
        self.assertEqual(sorted(p.returncode for p in procs), [0, 1], results)
        self.assertEqual(self.status()["state"], "confirmed")
        self.assertEqual(self.claude.read_bytes().count(b"private greeting"), 1)
        for secret in (self.sender, self.dest, "private greeting", "Example", str(self.project)):
            self.assertNotIn(secret, str(self.status()))

    def test_peer_codex_and_self_send(self):
        args = self.peer_args("codex")
        self.assertRaises(d.Halt, self.bound, [*args[:5], "--title", "Origin"])
        self.completed(self.local_process(self.bound(args), "codex"))
        self.assertEqual(self.status()["receipt_id"], self.key)

    def test_peer_missing_context_or_native_choice(self):
        args = self.peer_args()
        with contextlib.redirect_stderr(io.StringIO()):
            for flags in ([*args, "--via-courier"], [*args[:2], *args[3:]], [*args, "--copy", "x"]):
                self.assertRaises(SystemExit, self.bound, flags)
        for value in ("$" + "{CLAUDE_SESSION_ID}", "", str(uuid4())):
            self.assertRaises(d.Halt, self.bound, [*args[:-1], value])
        with patch.dict(os.environ, CLAUDE_SESSION_ID=self.sender):
            self.bound(args[:-2])
            self.assertRaises(d.Halt, self.bound, [*args[:-1], self.dest])
        with contextlib.chdir(self.project):
            self.assertRaises(d.Halt, self.bound, [*args[:-1], self.dest])
        self.run.assert_not_called()

    def test_peer_pending_claude(self):
        send = self.bound(self.peer_args())
        self.run.side_effect = None
        self.run.return_value = Mock(stdout=json.dumps(dict(session_id=self.dest, subtype="queued")))
        self.assertRaises(c.Stop, self.cli, *send)
        self.assertEqual(self.status()["delivery"], "queued")
        self.assertEqual(self.status()["state"], "uncertain")
        self.assertNotIn("receipt_id", self.status())
        self.assertRaises(c.Stop, self.cli, *send)
        self.run.assert_called_once()

    def test_peer_cold_codex(self):
        self.mode = "cold"
        self.completed(self.local_process(self.bound(self.peer_args("codex")), "codex"))
        self.assertEqual(self.status()["receipt_id"], self.key)

    def test_peer_changed_caller_and_note(self):
        args = self.peer_args()
        send = self.bound(args)
        self.assertRaises(c.Stop, self.cli, *["changed" if x == "private greeting" else x for x in send])
        self.sender_file.rename(self.sender_file.with_suffix(".old"))
        self.sender_file.write_bytes(self.sender_file.with_suffix(".old").read_bytes())
        self.assertRaises(c.Stop, self.cli, *send)
        self.run.assert_not_called()

    def test_peer_title_ambiguity(self):
        args = self.peer_args()
        self.append(self.sender_file, dict(type="custom-title", sessionId=self.sender, customTitle="Example"))
        self.assertRaises(d.Halt, self.bound, [*args[:5], *args[7:]])
        self.bound(args)
        self.run.assert_not_called()

    def test_return_missing_queue_evidence(self):
        args = self.prepare_return()
        with contextlib.chdir(self.project):
            self.completed(self.local_process(self.bound(args)))
        attempt = self.root / "attempts" / self.key / "status.json"
        record = json.loads(attempt.read_bytes())
        record["started"][0]["prompt_hash"] = "0" * 64
        attempt.write_text(json.dumps(record))
        self.assertRaises(d.Halt, self.cli, "--retrieve-copy", self.key)

    def test_peer_invalid_recipient_ids(self):
        # Every field agrees, including filename, transcript and provider index.
        # None of those should make a nil UUID or a noncanonical spelling valid.
        invalid = ("00000000-0000-0000-0000-000000000000", "malformed",
                   "ABCDEF00-1234-4321-8555-0123456789AB", uuid4().hex)
        for provider in ("claude", "codex"):
            args = self.peer_args(provider)
            send = self.bound(args)
            with contextlib.closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db:
                if provider == "claude":
                    self.claude.unlink()
                else:
                    db.execute("DELETE FROM threads WHERE name='Example'")
                    db.commit()
                for sid in invalid:
                    with self.subTest(provider=provider, sid=sid):
                        if provider == "claude":
                            path = self.claude.with_name(sid + ".jsonl")
                            self.append(path, dict(type="custom-title", sessionId=sid, customTitle="Example"),
                                        dict(type="user", sessionId=sid, cwd=str(self.project)))
                        else:
                            path = self.home / ".codex/sessions" / ("rollout-" + sid + ".jsonl")
                            self.append(path, dict(type="session_meta", payload=dict(id=sid, cwd=str(self.project))))
                            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,0)",
                                       (sid, "Example", str(self.project), str(path), "paginated"))
                            db.commit()
                        self.assertRaises(d.Halt, self.cli, *args, "--preview")
                        self.assertRaises(d.Halt, self.cli, *send)
                        path.unlink()
                        if provider == "codex":
                            db.execute("DELETE FROM threads WHERE id=?", (sid,))
                            db.commit()
        self.run.assert_not_called()
        self.assertFalse((self.root / "attempts").exists())

    def test_peer_mismatched_identity_before_send(self):
        for provider in ("codex", "claude"):
            args = self.peer_args(provider)
            send = self.bound(args)
            if provider == "codex":
                with contextlib.closing(sqlite3.connect(self.home / ".codex/state_5.sqlite")) as db:
                    sid, name = db.execute("SELECT id,rollout_path FROM threads WHERE name='Example'").fetchone()
                path = Path(name)
            else:
                sid, path = self.dest, self.claude
            path.write_bytes(path.read_bytes().replace(sid.encode(), str(uuid4()).encode()))
            self.assertRaises(d.Halt, self.cli, *args, "--preview")
            self.assertRaises(d.Halt, self.cli, *send)
        self.run.assert_not_called()

    def test_period_callback(self):
        self.suffix = "."
        self.submit()
        self.work()
        self.assertEqual(self.status()["return_state"], "verified")
        self.assertEqual(self.calls.count("queue"), 1)

    def test_period_peer(self):
        self.mode = "period"
        self.test_peer_codex_and_self_send()

    def test_period_cold_peer(self):
        self.mode = "cold-period"
        self.completed(self.local_process(self.bound(self.peer_args("codex")), "codex"))
        self.assertEqual(self.status()["receipt_id"], self.key)

    def test_period_return(self):
        args = self.prepare_return()
        self.mode = "period"
        with contextlib.chdir(self.project):
            self.completed(self.local_process(self.bound(args)))
        self.assertEqual(Path(self.cli("--retrieve-copy", self.key)["path"]).read_bytes(), self.revised.read_bytes())

    def test_legacy_return_proof(self):
        args = self.prepare_return()
        self.mode = "extra"
        with contextlib.chdir(self.project):
            proc = self.local_process(self.bound(args))
            proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 1)
        root = self.root / "attempts" / self.key
        (root / "dispatch.json").unlink()
        record = json.loads((root / "status.json").read_bytes())
        del record["dispatch_saved"]
        (root / "status.json").write_text(json.dumps(record))
        result = self.cli("--attempt-proof", self.key, "--project", str(self.cwd))
        self.assertEqual(result["state"], "uncertain")
        self.assertTrue(result["linked_reply"])
        self.assertFalse(result["snapshot_verified"])
        self.assertEqual((self.root / (self.cid + ".lock")).read_text(), self.key)
        self.assertNotIn("queue_id", self.status())

    def test_cold_return_ack(self):
        args = self.prepare_return()
        self.mode = "cold"
        with contextlib.chdir(self.project):
            self.completed(self.local_process(self.bound(args)))
        self.assertEqual(self.status()["receipt_id"], self.key)

    def test_period_cold_return_ack(self):
        args = self.prepare_return()
        self.mode = "cold-period"
        with contextlib.chdir(self.project):
            self.completed(self.local_process(self.bound(args)))
        self.assertEqual(self.status()["receipt_id"], self.key)

    def stranded_receipt(self, returning=False, linked=False):
        request = self.prepare_return() if returning else self.peer_args("codex")
        self.mode = "ok" if linked else "unlinked"
        with contextlib.chdir(self.project if returning else self.cwd):
            proc = self.local_process(self.bound(request), "claude" if returning else "codex")
            proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0 if linked else 1)
        journal = self.root / "attempts" / self.key / "status.json"
        data = json.loads(journal.read_bytes())
        self.assertEqual(data["delivery"], "receipt_verified")
        if linked:
            # Simulate interruption immediately after saving the linked reply.
            data.pop("confirmation")
            data["state"] = "uncertain"
            journal.write_text(json.dumps(data))
        sid = data["endpoints"]["codex"]
        history = self.home / ".codex/sessions" / ("rollout-" + sid + ".jsonl")
        args = ["--attempt-proof", self.key, "--project", str(self.cwd if returning else self.project)]
        return args, journal, data, history

    def reject_rewritten_reply(self, returning):
        args, journal, data, history = self.stranded_receipt(returning)
        original = journal.read_bytes()
        self.assertRaises(c.Stop, self.cli, *args)
        raw = history.read_bytes()
        corrected = raw.replace(b"REPLY " + b"f"*24, b"REPLY " + self.key.encode())
        self.assertNotEqual(raw, corrected)
        history.write_bytes(corrected)
        self.assertRaises(c.Stop, self.cli, *args)
        self.assertEqual(journal.read_bytes(), original)

    def test_proof_rewritten_peer(self):
        self.reject_rewritten_reply(False)

    def test_proof_rewritten_return(self):
        self.reject_rewritten_reply(True)

    def test_proof_receipt_boundary(self):
        import hashlib
        args, journal, data, history = self.stranded_receipt(linked=True)
        raw = history.read_bytes()
        self.append(history, dict(type="event_msg", payload=dict(type="task_started", turn_id="later")))
        self.assertTrue(self.cli(*args)["linked_reply"])
        earlier = raw[:raw.rfind(b"\n", 0, -1) + 1]
        without_reply = {k: v for k, v in data.items() if k not in ("reply_hash", "reply_to")}
        journal.write_text(json.dumps(without_reply))
        self.assertTrue(self.cli(*args)["linked_reply"])
        journal.write_text(json.dumps(dict(without_reply, receipt_size=len(earlier),
                                           receipt_hash=hashlib.sha256(earlier).hexdigest())))
        self.assertRaises(c.Stop, self.cli, *args)
        for field in ("receipt_id", "receipt_size", "receipt_hash", "delivery", "queue_id",
                      "reply_hash", "reply_to"):
            with self.subTest(field=field):
                journal.write_text(json.dumps({k: v for k, v in data.items() if k != field}))
                self.assertRaises(c.Stop, self.cli, *args)
        for field, value in (("receipt_id", "a"*24), ("receipt_size", True), ("receipt_size", len(raw)+10000),
                             ("receipt_hash", "0"*64), ("delivery", "queued"), ("reply_hash", "a"*64),
                             ("reply_to", "a"*24), ("queue_id", "bad"), ("confirmation", self.key)):
            with self.subTest(field=field, value=value):
                journal.write_text(json.dumps({**data, field: value}))
                self.assertRaises(c.Stop, self.cli, *args)

    def test_proof_return_later_append(self):
        args, journal, data, history = self.stranded_receipt(returning=True, linked=True)
        self.append(history, dict(type="event_msg", payload=dict(type="task_started", turn_id="later")))
        self.assertTrue(self.cli(*args)["linked_reply"])

        (journal.parent / "answer.txt").write_bytes(b"conflicting answer")
        self.assertRaises(c.Stop, self.cli, *args)

    def test_proof_queued_without_receipt(self):
        args, journal, data, history = self.stranded_receipt(linked=True)
        for field in ("receipt_size", "receipt_id", "receipt_hash", "reply_to", "reply_hash"):
            del data[field]
        data["delivery"] = "queued"
        journal.write_text(json.dumps(data))
        self.assertTrue(self.cli(*args)["linked_reply"])
        del data["queue_id"]
        journal.write_text(json.dumps(data))
        self.assertRaises(c.Stop, self.cli, *args)

    def test_read_only_peer_proof(self):
        send = self.bound(self.peer_args("codex"))
        self.mode = "extra"
        proc = self.local_process(send, "codex")
        proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 1)
        root = self.root / "attempts" / self.key
        args = ["--attempt-proof", self.key, "--project", str(self.project)]
        def snapshot():
            return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        before = snapshot()
        self.assertTrue(self.cli(*args)["snapshot_verified"])
        self.assertEqual(snapshot(), before)
        self.assertNotIn("queue_id", self.status())
        record = json.loads((root / "status.json").read_bytes())
        (root / "dispatch.json").unlink()
        self.assertRaises(d.Halt, self.cli, *args)
        del record["dispatch_saved"]
        (root / "status.json").write_text(json.dumps(record))
        before = snapshot()
        proof = self.cli(*args)
        self.assertTrue(proof["linked_reply"])
        self.assertFalse(proof["snapshot_verified"])
        self.assertNotIn("private greeting", str(proof))
        self.assertEqual(snapshot(), before)
        sid = record["endpoints"]["codex"]
        path = self.home / ".codex/sessions" / ("rollout-" + sid + ".jsonl")
        raw = path.read_bytes()
        path.write_bytes(raw.replace(b"REPLY ", b"OTHER "))
        self.assertRaises(c.Stop, self.cli, *args)
        path.write_bytes(raw + raw)
        self.assertRaises(c.Stop, self.cli, *args)
        self.run.assert_not_called()

    def test_peer_nil_queue_ack_is_uncertain(self):
        send = self.bound(self.peer_args("codex"))
        self.mode = "nil_ack"
        proc = self.local_process(send, "codex")
        proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 1)
        status = self.status()
        self.assertEqual(status["state"], "uncertain")
        for field in ("queue_id", "receipt_id", "confirmation"):
            self.assertNotIn(field, status)
        self.assertRaises(c.Stop, self.cli, *send)

    def test_peer_queue_ack_identity(self):
        valid = str(uuid4())
        nil = "00000000-0000-0000-0000-000000000000"
        line = f"Queued message {valid} for thread {self.cid}"
        self.assertEqual(cs.queue_ack(line + "\r\n", self.cid), valid)
        self.assertEqual(cs.queue_ack(line + ".\r\n", self.cid), valid)
        for bad in (line + "..", line + ". extra", line + ".\n" + line,
                    line.replace(valid, nil) + ".", line.replace(self.cid, str(uuid4())) + "."):
            self.assertIsNone(cs.queue_ack(bad, self.cid))
        for bad in (nil, "bad", valid.replace("-", ""), "ABCDEF00-1234-4321-8555-0123456789AB"):
            self.assertIsNone(cs.queue_ack(line.replace(valid, bad), self.cid))
            self.assertIsNone(cs.queue_ack(line.replace(self.cid, bad), bad))
        for bad in (line + "-extra", line.replace(self.cid, str(uuid4())), line + "\n" + line):
            self.assertIsNone(cs.queue_ack(bad, self.cid))

    def test_return_nil_callback_ack(self):
        self.failed("nil_ack", d.Halt, "confirmed", "uncertain")
        self.assertNotIn("return_queue_id", self.status())

    def test_return_nil_saved_queue_id(self):
        args = self.prepare_return()
        with contextlib.chdir(self.project):
            self.completed(self.local_process(self.bound(args)))
        attempt = self.root / "attempts" / self.key / "status.json"
        record = json.loads(attempt.read_bytes())
        record["queue_id"] = "00000000-0000-0000-0000-000000000000"
        attempt.write_text(json.dumps(record))
        self.assertRaises(d.Halt, self.cli, "--retrieve-copy", self.key)
        self.assertFalse(self.status()["copy_retrieved"])

    def test_peer_denied(self):
        send = self.bound(self.peer_args())
        with patch.object(c, "check_auth", side_effect=PermissionError):
            self.assertRaises(PermissionError, self.cli, *send)
        self.assertTrue(self.status()["denied"])
        self.assertEqual(self.status()["state"], "not_sent")
        self.assertRaises(c.Stop, self.cli, *send)
        self.run.assert_not_called()

    def test_peer_unknown_submission(self):
        send = self.bound(self.peer_args("codex"))
        self.mode = "timeout"
        proc = self.local_process(send, "codex")
        proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.status()["state"], "uncertain")
        self.assertRaises(c.Stop, self.cli, *send)

    def test_worker_process_boundary(self):
        # Put doubles only in a disposable copy. The real foreground CLI launches
        # the real worker process and exits while its synthetic turn is blocked.
        folder = self.home / "copy"
        folder.mkdir()
        for name in RUNTIME:
            shutil.copyfile(Path(c.__file__).parent / name, folder / name)
        with (folder / "courier.py").open("a", encoding="utf8") as out:
            out.write(PROVIDER_DOUBLE)
        env = c.environment()
        env.update(CODEX_THREAD_ID=self.cid, PATH="")
        result = subprocess.run([sys.executable, "-E", "-s", "-B", str(folder / "courier.py"),
                                 *self.options, "--send"], env=env, capture_output=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.key = json.loads(result.stdout)["id"]
        self.assertNotEqual(self.status()["state"], "confirmed")
        (self.home / "allow").touch()
        for _ in range(200):
            if self.status()["worker"] in ("done", "stopped"):
                break
            time.sleep(.05)
        self.assertEqual(self.status()["worker"], "done", self.status())
        got = subprocess.run([sys.executable, "-E", "-s", "-B", str(folder / "courier.py"),
                              "--async-reply", self.key], env=env, capture_output=True, timeout=12)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(json.loads(got.stdout)["body"], "offline")
        self.assertEqual(json.loads(got.stdout)["recipient_title"], "Example")
        self.assertTrue(self.status()["retrieved"])


PROVIDER_DOUBLE = r'''
if __name__ == "courier":
    def guard(event, args):
        if event in ("subprocess.Popen", "socket.connect", "socket.getaddrinfo"):
            raise AssertionError(event)
    sys.addaudithook(guard)
    binary = lambda name: name
    check_auth = lambda *_: None
    check_queue = lambda *_: None
    claude_state = lambda *_: "unloaded"
    app_server = lambda *_: dict(id=os.environ["CODEX_THREAD_ID"], cwd=str(Path.home() / "caller"))
    def run(cli, action, *args):
        if action == "--resume":
            for _ in range(200):
                if (Path.home() / "allow").exists():
                    break
                time.sleep(.05)
            else:
                raise TimeoutError
            row = dict(type="user", sessionId=args[0], cwd=str(Path.cwd()),
                       message=dict(role="user", content=args[-1]))
            with _active.selection.path.open("a") as f:
                f.write(json.dumps(row) + "\n")
            return argparse.Namespace(stdout=json.dumps(dict(session_id=args[0], subtype="success",
                                      result="REPLY " + _active.id + " offline")))
        assert action == "queue" and args[1] == os.environ["CODEX_THREAD_ID"]
        path = next((Path.home() / ".codex/sessions").glob("*.jsonl"))
        with path.open("a") as f:
            for entry in (
                    dict(type="event_msg", payload=dict(type="task_started", turn_id="t",
                         turn_attribution=dict(turn_trigger="queue"))),
                    dict(type="response_item", payload=dict(type="message", role="user",
                         content=[dict(type="input_text", text=args[-1])])),
                    dict(type="event_msg", payload=dict(type="task_complete", turn_id="t"))):
                f.write(json.dumps(entry) + "\n")
        return argparse.Namespace(stdout=f"Queued message {UUID(int=1)} for thread {args[1]}")
'''

LOCAL_DOUBLE = r'''
import sys, json, os
from types import SimpleNamespace
from uuid import uuid4
import courier as c

def guard(event, args):
    if event in ("subprocess.Popen", "socket.connect", "socket.getaddrinfo"):
        raise AssertionError(event)

sys.addaudithook(guard)

def binary(name):
    if "--peer" in sys.argv:
        assert name == sys.argv[sys.argv.index("--peer") + 1]
    return name

def run(cli, action, *args):
    if os.getenv("MODE") == "timeout":
        raise TimeoutError
    sid = c._active.selection.session
    reply = "REPLY " + ("f"*24 if os.getenv("MODE") == "unlinked" else c._active.id) + " offline"
    if cli == "claude":
        assert action == "--resume" and args[0] == sid
        rows = [dict(type="user", sessionId=sid, cwd=os.getcwd(),
                     message=dict(role="user", content=args[-1]))]
        result = json.dumps(dict(session_id=sid, subtype="success", result=reply))
    else:
        assert action == "queue" and args[1] == sid
        assert "--resume" not in args
        rows = [dict(type="event_msg", payload=dict(type="task_started", turn_id="R",
                     turn_attribution=dict(turn_trigger="queue"))),
                dict(type="response_item", payload=dict(type="message", role="user",
                     content=[dict(type="input_text", text=args[-1])])),
                dict(type="event_msg", payload=dict(type="task_complete", turn_id="R",
                     last_agent_message=reply))]
        queue_id = "00000000-0000-0000-0000-000000000000" if os.getenv("MODE") == "nil_ack" else uuid4()
        result = f"Queued message {queue_id} for thread {sid}"
        if "period" in os.getenv("MODE"):
            result += "."
        if os.getenv("MODE") == "extra":
            result += ".."
    with c._active.selection.path.open("a") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")
    return SimpleNamespace(stdout=result)

def wake(cli, target, dispatch, expected):
    assert os.getenv("MODE").startswith("cold")
    dispatch()
    return "REPLY " + c._active.id + " offline"


c.wake = wake
c.binary = binary
c.claude_state = lambda *_: "unloaded"
c.codex_state = lambda *_: ("unloaded" if os.getenv("MODE").startswith("cold") else "loaded", c._active.selection.path)
c.run = run
c.check_auth = c.check_queue = lambda *_: None
c.main()
'''
