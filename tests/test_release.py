import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release.py"


class ReleasePlanTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = Path(directory.name)
        self.notes = self.cwd / "notes.md"
        (self.cwd / "package.json").write_text('{"version": "0.1.0"}', encoding="utf-8")
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Release Test")
        self.git("config", "user.email", "release@example.test")
        self.commit("feat: initial plugin")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.cwd, capture_output=True, check=True)

    def commit(self, subject, body=None):
        args = ["commit", "--allow-empty", "-m", subject]
        if body:
            args.extend(["-m", body])
        self.git(*args)

    def plan(self, previous_tag=""):
        result = subprocess.run(
            [sys.executable, SCRIPT, "--previous-tag", previous_tag, "--notes-file", self.notes],
            cwd=self.cwd, capture_output=True, text=True, check=True,
        )
        return result.stdout.splitlines()

    def test_initial_release_and_same_commit_retry(self):
        self.assertEqual(self.plan(), ["version=0.1.0", "publish=true"])
        self.assertIn("initial plugin", self.notes.read_text(encoding="utf-8"))
        self.notes.unlink()
        self.git("tag", "v0.1.0")
        self.assertEqual(self.plan("v0.1.0"), ["version=0.1.0", "publish=false"])
        self.assertFalse(self.notes.exists())

    def test_patch_and_minor_bumps_with_release_range(self):
        self.git("tag", "v0.1.0")
        self.commit("Use a monochrome icon")
        self.assertEqual(self.plan("v0.1.0"), ["version=0.1.1", "publish=true"])
        self.git("switch", "-c", "feature")
        self.commit("feat(sources): add an import button")
        self.git("switch", "main")
        self.git("merge", "--no-ff", "feature")
        self.assertEqual(self.plan("v0.1.0"), ["version=0.2.0", "publish=true"])
        notes = self.notes.read_text(encoding="utf-8")
        self.assertIn("Changes since v0.1.0", notes)
        self.assertIn("add an import button", notes)
        self.assertIn("Use a monochrome icon", notes)
        self.assertNotIn("initial plugin", notes)

    def test_major_bump_and_breaking_change_notes(self):
        self.git("tag", "v0.7.3")
        self.commit("feat: add a preset")
        self.commit("refactor!: change source IDs")
        self.commit("fix: update settings format", "BREAKING CHANGE: Re-add your sources.\nUse the new IDs.")
        self.assertEqual(self.plan("v0.7.3"), ["version=1.0.0", "publish=true"])
        notes = self.notes.read_text(encoding="utf-8")
        self.assertIn("## Breaking changes", notes)
        self.assertIn("change source IDs", notes)
        self.assertIn("Re-add your sources.\n  Use the new IDs.", notes)
