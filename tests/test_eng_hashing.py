"""Phase 4E.1: streaming SHA-256 file-boundary integrity (no size limit, bounded memory, fail-closed)."""
from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.engineering import boundary, worktree
from orchestrator.engineering.worktree import snapshot
from tests.helpers import TempDirTestCase

MB = 1024 * 1024


def codes(rep):
    return sorted({v.code for v in rep.violations})


class StreamingHash(TempDirTestCase):
    def root(self):
        r = Path(tempfile.mkdtemp(dir=self.tmp))
        (r / "src").mkdir()
        return r

    def write_big(self, p: Path, size: int, fill=b"A"):
        with open(p, "wb") as f:
            left = size
            while left:
                n = min(left, MB)
                f.write(fill * n)
                left -= n

    def test_digest_matches_reference_for_files_over_the_old_limit(self):
        r = self.root()
        big = r / "src" / "big.txt"
        self.write_big(big, 5 * MB + 17)
        snap = snapshot(r)
        kind, size, digest = snap.files["src/big.txt"]
        ref = hashlib.sha256()
        with open(big, "rb") as f:
            for c in iter(lambda: f.read(MB), b""):
                ref.update(c)
        self.assertEqual((kind, size, digest), ("text", 5 * MB + 17, ref.hexdigest()))
        self.assertTrue(snap.complete)

    def test_one_byte_change_deep_inside_a_large_file_is_detected(self):
        r = self.root()
        big = r / "src" / "big.txt"
        self.write_big(big, 4 * MB)
        before = snapshot(r)
        os.utime(big, ns=(1, 1))                                    # same size; make mtime irrelevant
        with open(big, "r+b") as f:
            f.seek(3 * MB + 5)
            f.write(b"B")
        os.utime(big, ns=(1, 1))                                    # restore mtime: only the content differs
        after = snapshot(r)
        self.assertEqual(before.diff(after)["modified"], ["src/big.txt"])
        rep = boundary.check(before, after, allowed=["docs/**"], protected=())
        self.assertEqual(codes(rep), ["outside_allowed_boundary"])
        ok = boundary.check(before, after, allowed=["src/**"], protected=())
        self.assertTrue(ok.ok)

    def test_large_binary_is_classified_and_protected_large_file_is_flagged(self):
        r = self.root()
        before = snapshot(r)
        (r / "src" / "blob.bin").write_bytes(b"\x00" * (3 * MB))
        (r / ".env").write_bytes(b"S=" + b"x" * (3 * MB))
        after = snapshot(r)
        self.assertEqual(after.files["src/blob.bin"][0], "binary")
        rep = boundary.check(before, after, allowed=["**"], protected=boundary.effective_protected())
        self.assertEqual(codes(rep), ["protected_path_modified", "unexpected_binary_artifact"])

    def test_memory_use_is_bounded_regardless_of_file_size(self):
        r = self.root()
        self.write_big(r / "src" / "huge.bin", 64 * MB, b"\x01")
        tracemalloc.start()
        try:
            snap = snapshot(r)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(snap.files["src/huge.bin"][1], 64 * MB)
        self.assertLess(peak, 8 * MB, f"peak {peak} bytes suggests the file was read whole")

    def test_unreadable_file_makes_the_snapshot_incomplete_and_requires_review(self):
        r = self.root()
        (r / "src" / "a.py").write_text("a")
        (r / "src" / "locked.py").write_text("x")
        real = worktree._hash_file

        def deny(p):
            if Path(p).name == "locked.py":
                raise PermissionError("denied")
            return real(p)
        with mock.patch.object(worktree, "_hash_file", deny):
            snap = snapshot(r)
        self.assertFalse(snap.complete)
        self.assertEqual(snap.files["src/locked.py"][0], "unreadable")
        self.assertIn("src/locked.py", snap.problems[0])
        rep = boundary.check(snapshot(r), snap, allowed=["src/**"], protected=())
        self.assertFalse(rep.ok)
        self.assertIn("snapshot_incomplete", codes(rep))
        self.assertIn("locked.py", [v for v in rep.violations if v.code == "snapshot_incomplete"][0].detail)

    def test_file_modified_while_hashing_is_never_recorded_as_verified(self):
        r = self.root()
        f = r / "src" / "live.log"
        f.write_text("x")
        real = os.lstat
        calls = {"n": 0}

        def flaky(p, *a, **k):
            st = real(p, *a, **k)
            if Path(p).name == "live.log":
                calls["n"] += 1
                if calls["n"] % 2 == 0:                              # the "after" stat always differs
                    return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid,
                                           st.st_size, st.st_atime, st.st_mtime + 5, st.st_ctime))
            return st
        with mock.patch.object(worktree.os, "lstat", flaky):
            snap = snapshot(r)
        self.assertEqual(snap.files["src/live.log"][0], "unstable")
        self.assertFalse(snap.complete)
        self.assertIn("changed while", snap.problems[0])
        self.assertGreaterEqual(calls["n"], 2 * (worktree.HASH_RETRIES + 1))   # retried, then gave up

    def test_transient_modification_is_retried_and_then_verified(self):
        r = self.root()
        (r / "src" / "t.txt").write_text("stable")
        real, state = worktree._hash_file, {"n": 0}

        def once_unstable(p):
            state["n"] += 1
            if state["n"] == 1:
                raise worktree._Unstable("changed")
            return real(p)
        with mock.patch.object(worktree, "_hash_file", once_unstable):
            snap = snapshot(r)
        self.assertTrue(snap.complete)
        self.assertEqual(snap.files["src/t.txt"][0], "text")

    def test_link_swapped_in_for_a_file_is_not_followed(self):
        r = self.root()
        secret = Path(tempfile.mkdtemp(dir=self.tmp)) / "secret.txt"
        secret.write_text("outside")
        link = r / "src" / "l.txt"
        try:
            os.symlink(secret, link)
        except (OSError, NotImplementedError):
            self.skipTest("file symlinks unavailable")
        snap = snapshot(r)
        self.assertEqual(snap.files["src/l.txt"], ("link", 0, ""))
        rep = boundary.check(snapshot(self.root()), snap, allowed=["src/**"], protected=())
        self.assertTrue(snap.complete)

    def test_directory_junction_is_recorded_not_followed(self):
        r = self.root()
        target = Path(tempfile.mkdtemp(dir=self.tmp))
        self.write_big(target / "huge.bin", 3 * MB)
        link = r / "src" / "j"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        else:
            os.symlink(target, link)
        if not link.exists():
            self.skipTest("directory links unavailable")
        try:
            snap = snapshot(r)
            self.assertEqual(snap.files["src/j"][0], "link")
            self.assertNotIn("src/j/huge.bin", snap.files)
        finally:
            os.rmdir(link) if os.name == "nt" else os.unlink(link)

    def test_unreadable_directory_is_reported_not_skipped(self):
        r = self.root()
        real = os.scandir

        def deny(path="."):
            if str(path).endswith("src"):
                raise PermissionError(13, "denied", str(path))
            return real(path)
        with mock.patch.object(os, "scandir", deny):
            snap = snapshot(r)
        self.assertFalse(snap.complete)
        self.assertTrue(any("not readable" in p for p in snap.problems))

    def test_no_size_limit_constant_remains(self):
        self.assertFalse(hasattr(worktree, "HASH_LIMIT"))
        self.assertNotIn('"large"', Path(boundary.__file__).read_text(encoding="utf-8"))

    def test_unverifiable_snapshot_sends_the_task_to_review(self):
        from tests.eng_fixtures import EngCase  # noqa: F401  (ensures fixtures import; behaviour covered below)
        rep = boundary.check(snapshot(self.root()), _incomplete(), allowed=["**"], protected=())
        self.assertFalse(rep.verifiable)
        self.assertEqual(codes(rep), ["snapshot_incomplete"])


def _incomplete():
    s = worktree.Snapshot()
    s.note("x", "unreadable (PermissionError)")
    return s


if __name__ == "__main__":
    unittest.main()
