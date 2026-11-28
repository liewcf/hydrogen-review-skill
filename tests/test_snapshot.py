import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import review_snapshot as helper
import review_macos as launcher


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name).resolve()
        self.source = self.temp / "repo"
        self.source.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.temp), "PATH": os.defpath}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def prepare(self, entries):
        result = subprocess.run(
            [sys.executable, "-B", SCRIPTS / "review_snapshot.py", "prepare", "--source", self.source],
            input=json.dumps(entries), text=True, capture_output=True, check=True,
        )
        root = Path(result.stdout.strip())
        self.addCleanup(shutil.rmtree, root)
        return root

    def worktree_patch(self, before, after, *git_options):
        subprocess.run(["git", "init", "-q"], cwd=self.source, check=True)
        path = self.source / "sample.txt"
        path.write_bytes(before)
        subprocess.run(["git", "add", "sample.txt"], cwd=self.source, check=True)
        path.write_bytes(after)
        return subprocess.check_output(["git", *git_options, "diff"], cwd=self.source).decode("utf-8")

    def test_embedded_carriage_return_preserves_git_line_numbers(self):
        patch = self.worktree_patch(b"old\rfield\nlast\n", b"new\rfield\nlast\n")
        source = "new\rfield\nlast\n"
        root = self.prepare([dict(text=patch, base_version="index", version="worktree"),
                             dict(text=source, path="sample.txt", version="worktree")])
        name = "review-0001.txt"
        self.assertEqual((root / "inputs" / name).read_bytes(), patch.encode())
        lines = patch.split("\n")
        for content, version, line in [("-old\rfield", "index", 1), ("+new\rfield", "worktree", 1),
                                       (" last", "worktree", 2)]:
            self.assertEqual(helper.locate(root, name, lines.index(content) + 1),
                             dict(path="sample.txt", version=version, line=line))
        with self.assertRaises(ValueError):
            helper.locate(root, "review-0002.txt", 3)

    def test_suppressed_blank_context_maps_to_target(self):
        patch = self.worktree_patch(b"first\n\nold\n", b"first\n\nnew\n",
                                    "-c", "diff.suppressBlankEmpty=true")
        root = self.prepare([dict(text=patch, base_version="index", version="worktree")])
        lines = patch.splitlines()
        for content, version, line in [("", "worktree", 2), ("-old", "index", 3), ("+new", "worktree", 3)]:
            self.assertEqual(helper.locate(root, "review-0001.txt", lines.index(content) + 1),
                             dict(path="sample.txt", version=version, line=line))

    def test_selected_text_numbering_and_excerpt_lookup(self):
        (self.source / "AGENTS.md").write_text("unapproved working copy")
        text = "first\r\nsecond é\r\n"
        root = self.prepare([dict(path="AGENTS.md", version="index", text=text, start_line=41),
                             dict(path="empty.txt", version="index", text="")])
        inputs = root / "inputs"
        one = inputs / "review-0001.txt"
        two = inputs / "review-0002.txt"
        self.assertEqual(launcher.snapshot_inputs(inputs, [self.source]), [one, two])
        self.assertEqual(one.read_bytes(), text.encode())
        self.assertEqual(two.read_bytes(), b"")
        self.assertEqual((root / "line-map.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(inputs.stat().st_mode & 0o777, 0o700)
        result = subprocess.run(
            [sys.executable, "-B", SCRIPTS / "review_snapshot.py", "locate", root, one.name, "2"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(result.stdout), dict(path="AGENTS.md", version="index", line=42))
        self.assertEqual(helper.locate(root, one.name, 1, 2),
                         dict(path="AGENTS.md", version="index", line=41, end_line=42))
        for name, number in [(one.name, 0), (one.name, 3), (two.name, 1), ("../line-map.json", 1)]:
            with self.subTest(name=name, number=number), self.assertRaises(ValueError):
                helper.locate(root, name, number)

    def test_git_diff_maps_additions_deletions_and_context_across_files(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.source)

        git("init", "-q")
        before = "previous name.txt"
        after = "résumé.txt"
        (self.source / before).write_text("first\nold\n" + "context\n" * 10 + "last\n")
        (self.source / "removed.txt").write_text("deleted file")
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        git("mv", before, after)
        (self.source / after).write_text("first\nnew\n" + "context\n" * 10 + "updated\n")
        (self.source / "removed.txt").unlink()
        (self.source / "added.txt").write_text("new file")
        git("add", "-A")
        patch = git("diff", "--cached", "-M", "-U1").decode("utf-8")
        (self.source / after).write_text("later worktree text")
        root = self.prepare([dict(text=patch, base_version="HEAD", version="index")])
        name = "review-0001.txt"
        self.assertEqual((root / "inputs" / name).read_bytes(), patch.encode())
        lines = patch.splitlines()
        for content, path, version, number in [
            ("-old", before, "HEAD", 2), ("+new", after, "index", 2),
            (" first", after, "index", 1), ("+updated", after, "index", 13),
            ("-deleted file", "removed.txt", "HEAD", 1), ("+new file", "added.txt", "index", 1),
        ]:
            with self.subTest(content=content):
                self.assertEqual(helper.locate(root, name, lines.index(content) + 1),
                                 dict(path=path, version=version, line=number))
        for number, line in enumerate(lines, 1):
            if line.startswith(("@@", "diff --git", r"\ No newline")):
                with self.assertRaises(ValueError):
                    helper.locate(root, name, number)
        with self.assertRaisesRegex(ValueError, "split the range"):
            helper.locate(root, name, lines.index("-old") + 1, lines.index("+new") + 1)

    def test_failed_preparation_cleans_partial_snapshot(self):
        created = self.temp / "created"
        created.mkdir(mode=0o700)
        with mock.patch.object(helper.tempfile, "mkdtemp", return_value=str(created)):
            with self.assertRaisesRegex(ValueError, "Incomplete unified diff"):
                helper.prepare([dict(text="first", path="file", version="index"),
                                dict(text="--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n",
                                     base_version="HEAD", version="index")], self.source)
        self.assertFalse(created.exists())

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS sandbox")
    def test_prepared_line_map_is_unreadable_in_review_sandbox(self):
        root = self.prepare([dict(text="approved", path="private-name", version="index")])
        snapshot = root / "inputs"
        session, scratch, keychain = (self.temp / name for name in ("session", "scratch", "keychain"))
        for path in (session, scratch, keychain):
            path.mkdir()
        reader = Path("/bin/cat")
        profile = self.temp / "profile"
        profile.write_text(launcher.sandbox_profile(session, scratch, reader, snapshot,
                                                    [self.source], keychain, []))

        def read(path):
            return subprocess.run([launcher.SANDBOX, "-f", profile, reader, path],
                                  cwd=snapshot, capture_output=True, text=True)

        approved = read("review-0001.txt")
        self.assertEqual(approved.returncode, 0, approved.stderr)
        self.assertEqual(approved.stdout, "approved")
        denied = read(root / "line-map.json")
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(denied.stdout, "")
        self.assertIn("Operation not permitted", denied.stderr)


if __name__ == "__main__":
    unittest.main()
