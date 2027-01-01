"""Offline tests of a fresh install in two temporary skill directories."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

import install_skill as setup


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.files = setup.package(setup.ROOT)

    def test_install_and_verify_both_without_registration(self):
        setup.install(self.home, setup.HOSTS, self.files)
        setup.install(self.home, setup.HOSTS, self.files, check=True)
        setup.install(self.home, setup.HOSTS, self.files)
        self.assertFalse((self.home / ".courier").exists())
        for host in setup.HOSTS.values():
            folder = self.home / host / "skills" / "courier"
            for name, data in self.files.items():
                self.assertEqual((folder / name).read_bytes(), data)

    def test_plain_language_peer_routing(self):
        text = self.files[Path("SKILL.md")].decode("utf8")
        description = text.split("---", 2)[1]
        for phrase in ("even without saying Courier", "explicitly chosen up front",
                       "before any send", "Never switch after denial"):
            self.assertIn(phrase, description)
        for flag in ("--via-courier", "--native-unavailable", "--current-claude", "--return-copy"):
            self.assertIn(flag, text)

    def test_collision_preserves_other_skill(self):
        path = self.home / ".claude/skills/courier/SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text("custom")
        self.assertRaises(ValueError, setup.install, self.home, setup.HOSTS, self.files)
        self.assertEqual(path.read_text(), "custom")
        self.assertFalse((self.home / ".agents").exists())

    def test_check_does_not_install(self):
        self.assertRaises(ValueError, setup.install, self.home, ["claude"], self.files, True)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_installed_scripts_preview_by_title_from_unrelated_folder(self):
        setup.install(self.home, setup.HOSTS, self.files)
        project = self.home / "Demo Project"
        project.mkdir()
        cwd = self.home / "Another project"
        cwd.mkdir()
        title = "Studio • Test"
        sessions = dict(codex=str(uuid4()), claude=str(uuid4()))
        import re
        cc = self.home / ".claude/projects" / re.sub("[^a-zA-Z0-9]", "-", str(project))
        cc.mkdir(parents=True)
        entries = [dict(type="user", sessionId=sessions["claude"], cwd=str(project)),
                   dict(type="custom-title", sessionId=sessions["claude"], customTitle=title)]
        inherited = str(uuid4())
        former = [*entries, dict(type="agent-name", sessionId=inherited, agentName="Other")]
        (cc / (inherited + ".jsonl")).write_text(
            "".join(json.dumps(row) + "\n" for row in former), encoding="utf8")
        entries.append(dict(type="assistant", sessionId=sessions["claude"], cwd=str(cwd)))
        (cc / (sessions["claude"] + ".jsonl")).write_text(
            "".join(json.dumps(row) + "\n" for row in entries), encoding="utf8")
        history = self.home / ".codex/sessions" / ("rollout-" + sessions["codex"] + ".jsonl")
        history.parent.mkdir(parents=True)
        history.write_text(json.dumps(dict(type="session_meta", payload=dict(
            id=sessions["codex"], cwd=str(project)))) + "\n", encoding="utf8")
        db = sqlite3.connect(self.home / ".codex/state_5.sqlite")
        try:
            db.execute("CREATE TABLE threads(id,cwd,rollout_path,history_mode,archived,name)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?)",
                       (sessions["codex"], str(project), str(history), "paginated", 0, title))
            db.commit()
        finally:
            db.close()
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
        env.update(USERPROFILE=str(self.home), HOME=str(self.home), PATH="")
        for host, recipient in (("codex", "claude"), ("claude", "codex")):
            script = self.home / setup.HOSTS[host] / "skills/courier/scripts/courier.py"
            run = subprocess.run([sys.executable, "-E", "-s", "-B", str(script),
                                  "--to", recipient, "--title", title, "--message", "hello",
                                  "--preview"], env=env, cwd=cwd, capture_output=True, timeout=15)
            self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
            scope = json.loads(run.stdout)
            if host == "codex":
                env["CODEX_THREAD_ID"] = sessions["codex"]
                run = subprocess.run([sys.executable, "-E", "-s", "-B", str(script),
                                      "--to", "claude", "--title", title, "--message", "hello",
                                      "--async", "--preview"], cwd=project, env=env,
                                     capture_output=True, timeout=15)
                self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
                self.assertEqual(json.loads(run.stdout)["return_id"], sessions["codex"])
                del env["CODEX_THREAD_ID"]
            self.assertEqual(scope["endpoints"], {recipient: sessions[recipient]})
            self.assertEqual(scope["turns"], {host: 0, recipient: 1})
        self.assertFalse((self.home / ".courier").exists())
