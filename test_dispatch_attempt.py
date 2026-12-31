"""Synthetic profiles only. Never discover or invoke a provider."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
from uuid import uuid4

import courier as c
import dispatch_attempt


class DispatchTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(contextlib.chdir(home))
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.root = home / ".courier"
        self.route = self.root / "routes/lead-qa.json"
        self.route.parent.mkdir(parents=True)
        self.pair = dict(codex=str(uuid4()), claude=str(uuid4()), project=str(home))
        self.route.write_text(json.dumps(self.pair))
        self.file = home / "note.txt"
        self.file.write_text("QA private text")
        self.common = ["--route", "lead-qa"]
        self.direct = ["--direct", "--from", "codex", "--file", str(self.file)]
        self.auth = self.enterContext(patch.object(c, "check_auth"))
        self.enterContext(patch.object(c, "binary", side_effect=str))
        self.state = self.enterContext(patch.object(c, "claude_state", return_value="idle"))
        self.enterContext(patch.object(c, "check_queue"))
        self.enterContext(patch.object(c, "codex_state", return_value=("loaded", None)))
        self.launch = self.enterContext(patch.object(c, "run", side_effect=self.fake))
        self.enterContext(patch.object(c, "delivery_started", False))

    def fake(self, *args):
        self.assertEqual(args[:3], ("claude", "--resume", self.pair["claude"]))
        self.assertEqual(args[args.index("--max-turns")+1], "1")
        self.assertIn("--restricted", args)
        self.assertEqual(self.record()["state"], "uncertain")
        return Mock(stdout=json.dumps(dict(session_id=self.pair["claude"], subtype="success",
                                          result="REPLY " + c._active.id + " private answer")))

    def cli(self, *args):
        with patch.object(c.sys, "argv", ["courier.py", *args]):
            c.main()

    def send(self):
        self.cli(*self.common, "--send", *self.direct)

    def record(self):
        return json.loads(next((self.root / "attempts").glob("*/status.json")).read_text())

    def test_preview_and_counts(self):
        for args, counts in [(self.direct, (0, 1)), (["--probe"], (1, 2)),
                             (["--full", "--from", "codex", "--message", "x"], (2, 1)),
                             (["--full", "--from", "claude", "--message", "x"], (1, 2)),
                             (["--direct", "--from", "claude", "--message", "x"], (1, 0))]:
            self.cli(*self.common, "--preview", *args)
            data = json.loads(self.output.getvalue().splitlines()[-1])
            self.assertEqual(data["turns"], dict(zip(("codex", "claude"), counts)))
            self.assertEqual(data["endpoints"]["claude"], self.pair["claude"])
            self.assertEqual(data["project"], self.pair["project"])
            self.assertNotIn("billing", data)
            if args == self.direct:
                self.assertEqual(data["payload_sha256"], hashlib.sha256(self.file.read_bytes()).hexdigest())
                self.assertEqual(data["reply_destination"], "caller stdout")
        self.assertFalse((self.root / "attempts").exists())
        for mock in (self.launch, self.state, self.auth):
            mock.assert_not_called()

    def test_no_implicit_send(self):
        for args in ([], ["--send"], ["--send", "--from", "codex", "--message", "x"],
                     ["--send", "--probe", *self.direct], ["--send", "--full", *self.direct],
                     ["--send", *self.direct, "--from", "claude"], ["--send", *self.direct, "--yes"], ["--send", "--preview", *self.direct]):
            self.assertRaises(SystemExit, self.cli, *self.common, *args)
        self.launch.assert_not_called()

    def test_send_without_dialog_or_billing_attestation(self):
        with patch.dict(c.sys.modules, {"tkinter": None, "tkinter.ttk": None}), \
                patch("builtins.input", side_effect=AssertionError("Unexpected prompt")):
            self.send()
        self.launch.assert_called_once()
        status = self.record()
        self.assertEqual(status["state"], "confirmed")
        self.assertNotIn("attested_off", status)
        self.assertTrue(status["claimed_at"])
        self.assertFalse(list(self.root.glob("*.lock")))

    def test_recipient_drift(self):
        def change(*_):
            self.route.write_text(json.dumps(dict(self.pair, claude=str(uuid4()))))
        self.auth.side_effect = change
        self.assertRaises(c.Stop, self.send)
        self.launch.assert_not_called()

    def test_late_file_drift(self):
        self.auth.side_effect = lambda *a: self.file.write_text("changed")
        self.assertRaises(c.Stop, self.send)
        self.launch.assert_not_called()
        self.assertEqual(self.record()["state"], "not_sent")

    def test_expired(self):
        with patch.object(dispatch_attempt.time, "monotonic", side_effect=[1, 2, 125]):
            self.assertRaises(dispatch_attempt.Halt, self.send)
        self.launch.assert_not_called()

    def test_lock(self):
        lock = self.root / (self.pair["claude"] + ".lock")
        lock.write_text("other")
        self.assertRaises(c.Stop, self.send)
        self.assertEqual(lock.read_text(), "other")
        self.launch.assert_not_called()

    def test_busy(self):
        self.state.return_value = "busy"
        self.assertRaises(c.Stop, self.send)
        self.launch.assert_not_called()
        self.assertEqual(self.record()["state"], "not_sent")

    def test_explicit_local_prelaunch_denial(self):
        self.auth.side_effect = PermissionError("fake preflight refused")
        self.assertRaises(PermissionError, self.send)
        self.launch.assert_not_called()
        self.assertEqual(self.record()["state"], "not_sent")
        self.assertFalse(list(self.root.glob("*.lock")))

    def test_interrupted_initialization_does_not_block_send(self):
        with patch.object(Path, "replace", side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt, self.send)
        orphan, = (self.root / "attempts").iterdir()
        self.assertFalse((orphan / "status.json").exists())
        self.assertFalse((orphan / "consumed").exists())
        self.cli("--attempt-status", orphan.name)
        record = json.loads(self.output.getvalue().splitlines()[-1])
        self.assertTrue(record["initialization_incomplete"])
        self.assertEqual(record["state"], "not_sent")
        self.launch.assert_not_called()
        self.send()
        self.launch.assert_called_once()
        self.assertEqual(self.record()["state"], "confirmed")

    def test_missing_claimed_status_fails_closed(self):
        prior = self.root / "attempts" / ("a" * 24)
        prior.mkdir(parents=True)
        (prior / "consumed").touch()
        self.assertRaises(dispatch_attempt.Halt, self.cli, "--attempt-status", prior.name)
        self.assertRaises(dispatch_attempt.Halt, self.send)
        self.launch.assert_not_called()
        self.assertFalse(list(self.root.glob("*.lock")))

    def test_unknown_attempt_is_not_reported_as_unsent(self):
        self.assertRaises(FileNotFoundError, self.cli, "--attempt-status", "a" * 24)

    def test_uncertain_restart(self):
        self.launch.side_effect = TimeoutError()
        self.assertRaises(TimeoutError, self.send)
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertEqual(len(list(self.root.glob("*.lock"))), 2)
        self.assertRaises(c.Stop, self.send)
        for lock in self.root.glob("*.lock"):
            lock.unlink()
        self.assertRaises(dispatch_attempt.Halt, self.send)
        self.launch.assert_called_once()

    def test_wrong_reply(self):
        self.launch.side_effect = None
        self.launch.return_value.stdout = json.dumps(dict(session_id=self.pair["claude"],
                                                          subtype="success", result="REPLY wrong ok"))
        self.assertRaises(c.Stop, self.send)
        self.assertEqual(self.record()["state"], "uncertain")
        self.assertNotIn("confirmation", self.record())

    def test_interrupt_after_reply(self):
        with patch.object(dispatch_attempt.Attempt, "finish", side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt, self.send)
        status = self.record()
        self.assertEqual(status["reply_to"], status["id"])
        self.assertEqual(status["state"], "uncertain")
        self.assertEqual(len(list(self.root.glob("*.lock"))), 2)
        self.assertRaises(c.Stop, self.send)
        self.launch.assert_called_once()

    def test_consumed_and_status(self):
        self.send()
        status = self.record()
        self.assertEqual(status["state"], "confirmed")
        self.assertEqual(status["reply_to"], status["confirmation"])
        self.assertEqual(status["confirmation"], status["id"])
        self.assertNotIn("private", str(status))
        self.output.seek(0)
        self.output.truncate()
        self.cli("--attempt-status", status["id"])
        self.assertNotIn(self.pair["claude"], self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())
        with patch.object(dispatch_attempt.secrets, "token_hex", return_value=status["id"]):
            self.assertRaises(FileExistsError, self.send)
        self.launch.assert_called_once()
        self.assertFalse(list(self.root.glob("*.lock")))

    def test_no_silent_imported_exchange(self):
        self.assertRaises(c.Stop, c.exchange, self.pair["claude"], self.pair["codex"],
                          "codex", "message", "test", direct=True)
        self.assertRaises(c.Stop, c.probe, self.pair["claude"], self.pair["codex"], True)
        self.launch.assert_not_called()

    def test_reuse_inside_process(self):
        summary = dict(endpoints=self.pair, turns=dict(claude=1, codex=0),
                       mode="direct", recipient="claude")
        attempt = dispatch_attempt.Attempt(self.root, summary, lambda: None)
        self.assertRaises(dispatch_attempt.Halt, attempt.start, "claude", self.pair["claude"], "early")
        attempt.claim()
        self.assertRaises(dispatch_attempt.Halt, attempt.claim)
        self.assertRaises(dispatch_attempt.Halt, attempt.start, "codex", self.pair["codex"], "extra")
        attempt.start("claude", self.pair["claude"], "once")
        self.assertRaises(dispatch_attempt.Halt, attempt.start, "claude", self.pair["claude"], "again")

    def test_expiry_after_preflight(self):
        def expire(*_):
            c._active.deadline = 0
        self.auth.side_effect = expire
        self.assertRaises(dispatch_attempt.Halt, self.send)
        self.launch.assert_not_called()
        self.assertEqual(self.record()["state"], "not_sent")

    def test_project_rebinding(self):
        def change(*_):
            self.route.write_text(json.dumps(dict(self.pair, project=str(self.root))))
        self.auth.side_effect = change
        self.assertRaises(c.Stop, self.send)
        self.launch.assert_not_called()

    def test_no_route_or_mode_swaps(self):
        summary = dict(endpoints=self.pair, turns=dict(claude=1, codex=0),
                       mode="direct", recipient="claude")
        attempt = dispatch_attempt.Attempt(self.root, summary, lambda: None)
        attempt.claim()
        summary["mode"] = "full"
        self.assertRaises(dispatch_attempt.Halt, attempt.start, "claude", self.pair["claude"], "extra")

    def simulated_roundtrip(self, flags, sequence):
        def respond(provider, session, prompt):
            active = c._active
            active.start(provider, session, prompt)
            marker = active.id[:12].upper() + "-CAFED00D"
            if "--probe" in flags:
                return ["PING ", "ACK ", "RECEIVED "][len(active.data["started"])-1] + marker
            if len(sequence) == 1:
                return "REPLY " + active.id + " answer"
            return ["SEND " + active.id, "REPLY " + active.id + " answer",
                    "RECEIVED " + active.id][len(active.data["started"])-1]

        def codex(cli, session, prompt, expected):
            answer = respond("codex", session, prompt)
            self.assertTrue(expected(answer))
            return answer

        with patch.object(c, "codex_turn", side_effect=codex), \
                patch.object(c, "ask", side_effect=lambda cli, sid, p, allow: respond("claude", sid, p)):
            self.cli(*self.common, "--send", *flags)
        record = self.record()
        self.assertEqual(record["state"], "confirmed")
        self.assertEqual([r["provider"] for r in record["started"]], sequence)
        self.assertEqual(record["id"], record["reply_to"])
        self.assertEqual(record["id"], record["confirmation"])

    def test_full_codex(self):
        self.simulated_roundtrip(["--full", "--from", "codex", "--message", "hello"],
                                 ["codex", "claude", "codex"])

    def test_full_claude(self):
        self.simulated_roundtrip(["--full", "--from", "claude", "--message", "hello"],
                                 ["claude", "codex", "claude"])

    def test_explicit_probe(self):
        self.simulated_roundtrip(["--probe"], ["claude", "codex", "claude"])

    def test_reverse_direct(self):
        self.simulated_roundtrip(["--direct", "--from", "claude", "--message", "hello"],
                                 ["codex"])

    def delay_journal(self, change, turn=1):
        original = dispatch_attempt.Attempt.update

        def update(attempt, state, **fields):
            original(attempt, state, **fields)
            if state == "uncertain" and len(fields.get("started", [])) == turn:
                change(attempt)

        self.enterContext(patch.object(dispatch_attempt.Attempt, "update", update))

    def test_expiry_during_start_write(self):
        clock = self.enterContext(patch.object(dispatch_attempt.time, "monotonic", return_value=10))
        self.delay_journal(lambda _: setattr(clock, "return_value", 131))
        self.assertRaises(dispatch_attempt.Halt, self.send)
        self.launch.assert_not_called()
        self.assertEqual(self.record()["state"], "not_sent")
        self.assertEqual(self.record()["started"], [])
        self.assertFalse(list(self.root.glob("*.lock")))

    def test_codex_queue_payload_changed_during_write(self):
        self.delay_journal(lambda _: self.file.write_text("new"))
        def queue(cli, sid, prompt, expected):
            c.enqueue(cli, sid, prompt)
        self.launch.side_effect = AssertionError("queue launched")
        with patch.object(c, "codex_turn", side_effect=queue):
            self.assertRaises(c.Stop, self.cli, *self.common, "--send", "--direct",
                              "--from", "claude", "--file", str(self.file))
        self.launch.assert_not_called()
        self.assertEqual(self.record()["state"], "not_sent")

    def test_lost_lock_during_start(self):
        path = self.root / (self.pair["claude"] + ".lock")
        self.delay_journal(lambda _: path.write_text("another owner"))
        self.assertRaises(c.Stop, self.send)
        self.launch.assert_not_called()
        self.assertEqual(path.read_text(), "another owner")

    def test_route_changed_during_start(self):
        self.delay_journal(lambda _: self.route.write_text("{}"))
        self.assertRaises(c.Stop, self.send)
        self.launch.assert_not_called()

    def test_late_expiry_preserves_earlier_evidence(self):
        self.delay_journal(lambda a: setattr(a, "deadline", 0), turn=3)

        def answer(cli, sid, prompt, expected):
            c._active.start("codex", sid, prompt)
            return "REPLY " + c._active.id + " answer"

        def register(*args):
            return Mock(stdout=json.dumps(dict(session_id=self.pair["claude"], subtype="success",
                                               result="SEND " + c._active.id)))
        self.launch.side_effect = register
        with patch.object(c, "codex_turn", side_effect=answer):
            self.assertRaises(dispatch_attempt.Halt, self.cli, *self.common, "--send", "--full",
                              "--from", "claude", "--message", "question")
        self.launch.assert_called_once()
        status = self.record()
        self.assertEqual(status["state"], "uncertain")
        self.assertEqual(status["reply_to"], status["id"])
        self.assertEqual(len(status["started"]), 2)
        self.assertTrue(status["claimed_at"])
        self.assertEqual(status["stopped_before_launch"], "claude")
        self.assertEqual(len(list(self.root.glob("*.lock"))), 2)

    def test_exactly_one_message_in_matched_queue_turn(self):
        def turn(key, messages):
            start = dict(type="event_msg", payload=dict(type="task_started", turn_id=key,
                         turn_attribution=dict(turn_trigger="queue")))
            end = dict(type="event_msg", payload=dict(type="task_complete", turn_id=key,
                       last_agent_message=key))
            return [start, *(dict(type="response_item", payload=dict(type="message",
                    role="user", content=content)) for content in messages), end]

        def read(messages):
            entries = turn("before", [other, other]) + turn("matched", messages) + turn("after", [other])
            self.file.write_text("".join(json.dumps(x) + "\n" for x in entries))
            return c.wait_history(self.file, 0, "expected", 1)

        exact = [dict(type="input_text", text="expected")]
        other = [dict(type="input_text", text="unrelated")]
        self.assertEqual(read([exact]), "matched")
        for messages in ([other, exact], [exact, other], [exact, exact], [exact + other],
                         [exact + [dict(type="input_image")]], [[], exact]):
            with self.subTest(messages=messages):
                self.assertRaisesRegex(c.Stop, "batched", read, messages)

    def test_context_notes_are_not_messages(self):
        env = ("environments.environment_context", dict(type="harness", hook=False))
        rules = ("agents_md.instructions", dict(type="agents_md"))
        typed = ("user.text", dict(type="user"))

        def item(*parts, text="<environment_context>", **changes):
            labels = dict(content_item_kinds=[kind for kind, _ in parts],
                          content_item_metadata=[dict(provenance=p) for _, p in parts])
            return dict(type="response_item", payload=dict(type="message", role="user",
                        content=[dict(type="input_text", text=text) for _ in parts],
                        internal_chat_message_metadata_passthrough=labels | changes))

        def read(*items):
            start = dict(type="event_msg", payload=dict(type="task_started", turn_id="a",
                         turn_attribution=dict(turn_trigger="queue")))
            end = dict(type="event_msg", payload=dict(type="task_complete", turn_id="a",
                       last_agent_message="answer"))
            self.file.write_text("".join(json.dumps(x) + "\n" for x in (start, *items, end)))
            return c.wait_history(self.file, 0, "expected", 1)

        sent = item(typed, text="expected")
        for notes in ([item(env)], [item(rules)], [item(rules, env)], [item(rules), item(env)]):
            with self.subTest(notes=notes):
                self.assertEqual(read(*notes, sent), "answer")
                self.assertEqual(read(sent, *notes), "answer")
        for other in (item(typed), item(env, typed), item(("skills.selected_skill_instructions",
                      dict(type="skills"))), item(("environments.environment_context", dict(type="user"))),
                      item((env[0], dict(type="harness", hook=True))), item(("user.text", env[1])),
                      item((env[0], rules[1])), item(env, content_item_kinds=[]),
                      item(env, content_item_metadata=[]), item(env, content_item_kinds=None),
                      item(env, content_item_kinds=[env[0]] * 2), item(env, content_item_metadata=[None]),
                      item(env, content_item_kinds=[[]]), item(),
                      item(env, typed, content_item_kinds=[env[0]],
                           content_item_metadata=[dict(provenance=env[1])])):
            with self.subTest(other=other):
                self.assertRaisesRegex(c.Stop, "batched", read, other, sent)
                self.assertRaisesRegex(c.Stop, "batched", read, item(env), other, sent)
                self.assertRaisesRegex(c.Stop, "batched", read, sent, other)
        unlabelled = item(env)
        del unlabelled["payload"]["internal_chat_message_metadata_passthrough"]
        self.assertRaisesRegex(c.Stop, "batched", read, unlabelled, sent)
        # A note never stands in for the message itself.
        self.assertRaises(c.Stop, read, item(env, text="expected"))
