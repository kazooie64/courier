import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import courier
from code_order import CodeJob, CodeError, function, replace_function


BASE = "def valid(n):\n    return n > 0\n"
FIX = "def valid(n):\n    return n >= 0\n"


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.repo = home / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "sample.py").write_text(BASE)
        (self.repo / "test_sample.py").write_text(
            "import unittest, sample\nclass Suite(unittest.TestCase):\n"
            "    def test_positive(self): self.assertTrue(sample.valid(1))\n")
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "--no-gpg-sign", "-qm", "initial")
        self.base = self.git("rev-parse", "HEAD")
        self.cases = home / "cases.json"
        self.cases.write_text('[{"args":[0],"expected":true},{"args":[-1],"expected":false}]')
        self.job = CodeJob(self.repo, "sample:valid", self.cases)
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        with patch.object(Path, "home", return_value=home):
            self.order = courier.Order(uuid4(), "code", [])
            self.order.reserve("abc", "claude", "include zero")
        self.calls = []

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def execute(self, proposal=FIX, verdict="APPROVE", stale=False):
        def deliver(provider, prompt, expected):
            self.calls.append(provider)
            if provider == "codex":
                result = "PATCH abc\n" + proposal
            else:
                self.assertIn("-    return n > 0", prompt)
                self.assertIn("+    return n >= 0", prompt)
                sha = "stale" if stale else self.order.record["commit"]
                result = f"REVIEW abc {sha} {verdict} Boundary checked independently."
            if not expected(result):
                raise CodeError("Unlinked reply")
            return result

        self.job.execute(self.order, "include zero", "abc", "codex", "claude", deliver, "")

    def test_approval(self):
        (self.repo / "sample.py").write_text("# user's uncommitted edits\n")
        self.execute()
        self.assertEqual(self.calls, ["codex", "claude"])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual((self.repo / "sample.py").read_text(), "# user's uncommitted edits\n")
        self.assertEqual(self.order.record["state"], "approved")
        self.assertEqual(self.order.record["baseline"]["failed"], [0])
        for name in ("build", "review"):
            self.assertEqual((self.order.path / name / "sample.py").read_text(), FIX)
        self.assertEqual(self.order.record["review_tests"]["failed"], [])

    def test_rejection(self):
        self.assertRaises(CodeError, self.execute, verdict="REJECT")
        self.assertEqual(self.order.record["state"], "rejected")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_wrong_commit(self):
        self.assertRaisesRegex(CodeError, "Unlinked", self.execute, stale=True)
        self.assertNotEqual(self.order.record["state"], "approved")

    def test_unit_failure_blocks_review(self):
        self.assertRaisesRegex(CodeError, "unit tests failed", self.execute,
                               "def valid(n):\n    return n == 0")
        self.assertEqual(self.calls, ["codex"])

    def test_case_failure_blocks_review(self):
        self.assertRaisesRegex(CodeError, "acceptance", self.execute,
                               "def valid(n):\n    return True")
        self.assertEqual(self.calls, ["codex"])

    def test_unsafe_edits(self):
        for code in ["import os", "return open('secret')", "return n.__class__",
                     "return eval(n)", "n[0] = 2", "return globals()", "while True: pass",
                     "return n\nprint('extra')"]:
            self.assertRaises(CodeError, replace_function, BASE, function(BASE, "valid"),
                              "def valid(n):\n    " + code)
        for target in ["../foo:fn", "test_sample:fn", "x:y:z"]:
            self.assertRaises(CodeError, CodeJob, self.repo, target, self.cases)


class RouteTests(unittest.TestCase):
    def test_windows_device_routes(self):
        cases = json.loads(Path(__file__).with_name("route_cases.json").read_text(encoding="utf8"))
        for case in cases:
            self.assertIs(courier.valid_route_name(*case["args"]), case["expected"])
        for prefix in ("COM", "lPt"):
            for digit in "123456789":
                self.assertFalse(courier.valid_route_name(prefix + digit))
        self.assertTrue(courier.valid_route_name("AUX_"))
