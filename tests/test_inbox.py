import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import inbox


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.src, self.dst = self.folder / "incoming", self.folder / "album"
        self.src.mkdir()
        self.dst.mkdir()
        self.photo = self.src / "one.JPG"
        self.photo.write_bytes(b"one")
        os.utime(self.photo, (1738368000, 1738368000))
        self.target = self.dst / "2025-02" / "photos" / "one.JPG"

    def batch(self, apply=True):
        self.log = io.StringIO()
        with contextlib.redirect_stdout(self.log):
            return inbox.archive_batch(self.src, self.dst, 0, apply)

    def test_preview(self):
        self.assertEqual(self.batch(False), 0)
        self.assertNotIn("one.JPG", self.log.getvalue())
        self.assertEqual(list(self.dst.iterdir()), [])

    def test_reject_abbreviated_apply(self):
        with patch("sys.argv", ["inbox.py", str(self.src), str(self.dst), "--a"]), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
            inbox.main()
        self.assertEqual(err.exception.code, 2)
        self.assertEqual(list(self.dst.iterdir()), [])

    def test_directory_occupies_target(self):
        self.photo.rename(self.src / "a.jpg")
        last = self.src / "z.jpg"
        last.write_bytes(b"last")
        os.utime(last, (1738368000, 1738368000))
        occupied = self.target.parent / "z.jpg"
        occupied.mkdir(parents=True)
        for apply in (False, True):
            self.assertEqual(self.batch(apply), 1)
            self.assertIn("重名冲突 1", self.log.getvalue())
            self.assertEqual(list(occupied.parent.iterdir()), [occupied])

    def test_file_blocks_parent(self):
        self.photo.rename(self.src / "a.jpg")
        for i, (leaf, kind) in enumerate([("z.jpg", ""), ("z.jpg", "photos"), ("z.mov", "videos")]):
            with self.subTest(kind=kind):
                self.dst = self.folder / str(i)
                last = self.src / leaf
                last.write_bytes(b"last")
                os.utime(last, (1738367999, 1738367999))
                blocked = self.dst / "2025-01" / kind
                blocked.parent.mkdir(parents=True)
                blocked.write_bytes(b"untouched")
                for apply in (False, True):
                    self.assertEqual(self.batch(apply), 1)
                    self.assertIn("重名冲突 1", self.log.getvalue())
                    self.assertFalse((self.dst / "2025-02").exists())
                    self.assertEqual(blocked.read_bytes(), b"untouched")
                last.unlink()

    def test_repeat(self):
        (self.src / "zz.jpg").write_bytes(b"one")
        self.assertEqual(self.batch(), 0)
        self.assertEqual(self.target.read_bytes(), self.photo.read_bytes())
        self.assertEqual(self.batch(), 0)
        self.assertIn("内容重复 2", self.log.getvalue())
        self.assertEqual(len(list(self.src.iterdir())), 2)
        self.assertEqual(sum(p.is_file() for p in self.dst.rglob("*")), 1)

    def test_nested_and_ignored(self):
        (self.src / "nested").mkdir()
        clip = self.src / "nested" / "sample.mov"
        clip.write_bytes(b"movie")
        os.utime(clip, (1738367999, 1738367999))
        (self.src / "notes.txt").write_bytes(b"untouched")
        self.batch()
        self.assertEqual((self.dst / "2025-01/videos/sample.mov").read_bytes(), b"movie")
        self.assertEqual(list(self.dst.rglob("notes.txt")), [])

    def test_conflict_holds_batch(self):
        (self.src / "other.mov").write_bytes(b"movie")
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"two")
        self.assertEqual(self.batch(), 1)
        self.assertEqual(self.target.read_bytes(), b"two")
        self.assertEqual(list(self.dst.rglob("other.mov")), [])

    def test_empty_or_pending(self):
        for name in ("empty.mp4", "later.jpg.part"):
            p = self.src / name
            p.touch()
            with self.assertRaises(inbox.Stop):
                self.batch()
            self.assertEqual(list(self.dst.iterdir()), [])
            p.unlink()

    def test_changed_while_waiting(self):
        with patch.object(inbox.time, "sleep", side_effect=lambda _: self.photo.write_bytes(b"longer")):
            with self.assertRaises(inbox.Stop):
                self.batch()
        self.assertEqual(list(self.dst.iterdir()), [])

    def test_nested_roots(self):
        self.dst = self.src / "album"
        self.dst.mkdir()
        with self.assertRaises(inbox.Stop):
            self.batch()

    def test_reparse_point(self):
        with patch.object(Path, "lstat") as info:
            info.return_value.st_file_attributes = 0x400
            info.return_value.st_mode = 0o100600
            with self.assertRaises(inbox.Stop):
                inbox.checked(self.photo)

    def test_destination_appears_mid_copy(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"never replace")
        state = inbox.stamp(self.photo.stat())
        with self.assertRaises(FileExistsError):
            inbox.copy_one(self.photo, state, self.target, inbox.digest(self.photo, state))
        self.assertEqual(self.target.read_bytes(), b"never replace")

    def test_mismatched_digest(self):
        with self.assertRaises(inbox.Stop):
            inbox.copy_one(self.photo, inbox.stamp(self.photo.stat()), self.target, b"wrong")
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.dst.rglob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
