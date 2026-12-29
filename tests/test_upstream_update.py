#!/usr/bin/env python3
"""Unit tests for scripts/upstream_update.py."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT / "scripts"))

import upstream_update


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout


class UpstreamUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.tmp = Path(self.tempdir.name)
        self.patches = self.tmp / "patches"
        self.patches.mkdir()
        self.state_dir = self.tmp / "state"
        self.repo = self.state_dir / "repo"
        self.upstream = self.tmp / "upstream"
        self.upstream.mkdir()
        env = mock.patch.dict(
            os.environ,
            {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
        )
        env.start()
        self.addCleanup(env.stop)
        _git(self.upstream, "init", "-q", "-b", "main")
        _git(self.upstream, "config", "user.name", "Test")
        _git(self.upstream, "config", "user.email", "test@example.com")
        (self.upstream / "a.txt").write_text("one\ntwo\nthree\n")
        (self.upstream / "b.txt").write_text("alpha\nbeta\n")
        _git(self.upstream, "add", "-A")
        _git(self.upstream, "commit", "-qm", "base")
        self.base = _git(self.upstream, "rev-parse", "HEAD").strip()

        self.patch_file = self.patches / "0001-change-a.patch"
        (self.upstream / "a.txt").write_text("one\nTWO\nthree\n")
        self.patch_file.write_text(_git(self.upstream, "diff"))
        _git(self.upstream, "checkout", "--", "a.txt")

        for target, value in (
            ("MIRROR", self.upstream),
            ("REPO", self.repo),
            ("STATE_DIR", self.state_dir),
            ("STATE", self.state_dir / "state.json"),
            ("PATCH_DIR", self.patches),
            ("LOCK", self.tmp / "upstream.lock"),
        ):
            patcher = mock.patch.object(upstream_update, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def advance_upstream(self, name: str, content: str) -> str:
        (self.upstream / name).write_text(content)
        _git(self.upstream, "add", "-A")
        _git(self.upstream, "commit", "-qm", f"change {name}")
        return _git(self.upstream, "rev-parse", "HEAD").strip()

    def test_lock_roundtrip_preserves_comments(self):
        lock = self.tmp / "upstream.lock"
        lock.write_text(
            "# pinned\nUPSTREAM_URL=https://example.invalid/incus-os.git\n"
            "UPSTREAM_COMMIT=aaaa\nUPSTREAM_DATE=2026-01-01\n"
        )
        upstream_update.write_lock("bbbb", "2026-02-02", lock)
        text = lock.read_text()
        self.assertIn("# pinned", text)
        self.assertIn("UPSTREAM_COMMIT=bbbb", text)
        self.assertIn("UPSTREAM_DATE=2026-02-02", text)
        self.assertEqual(upstream_update.read_lock(lock)["UPSTREAM_COMMIT"], "bbbb")

    def test_slugify(self):
        self.assertEqual(
            upstream_update.slugify("Route Metric Support!"), "route-metric-support"
        )
        self.assertEqual(upstream_update.slugify("---"), "patch")

    def test_clean_update_exports_patches(self):
        new_commit = self.advance_upstream("b.txt", "alpha\nbeta\ngamma\n")
        upstream_update.create_stack(self.base, [self.patch_file])
        self.assertEqual(upstream_update.start_rebase(self.base, new_commit), 0)

        names = upstream_update.export_stack(new_commit, ["0001-change-a.patch"])
        self.assertEqual(names, ["0001-change-a.patch"])
        exported = self.patches / names[0]
        self.assertIn("TWO", exported.read_text())
        subprocess.run(
            ["git", "-C", str(self.upstream), "apply", "--check", str(exported)],
            check=True,
        )

        lock = self.tmp / "upstream.lock"
        lock.write_text("UPSTREAM_COMMIT=old\nUPSTREAM_DATE=old\n")
        upstream_update.write_lock(new_commit, "2026-02-02", lock)
        self.assertEqual(upstream_update.read_lock(lock)["UPSTREAM_COMMIT"], new_commit)

    def test_conflict_leaves_resumable_rebase(self):
        (self.upstream / "a.txt").write_text("one\nTWO\nthree\n")
        _git(self.upstream, "add", "-A")
        _git(self.upstream, "commit", "-qm", "upstream conflicting change")
        new_commit = _git(self.upstream, "rev-parse", "HEAD").strip()
        self.patch_file.write_text(
            "diff --git a/a.txt b/a.txt\n"
            "--- a/a.txt\n"
            "+++ b/a.txt\n"
            "@@ -1,3 +1,3 @@\n"
            " one\n"
            "-two\n"
            "+patched\n"
            " three\n"
        )

        upstream_update.create_stack(self.base, [self.patch_file])
        self.assertEqual(upstream_update.start_rebase(self.base, new_commit), 1)
        self.assertTrue(upstream_update.rebase_in_progress())
        conflicted = (self.repo / "a.txt").read_text()
        self.assertIn("<<<<<<<", conflicted)

        (self.repo / "a.txt").write_text("one\nPATCHED\nthree\n")
        upstream_update.git(self.repo, "add", "a.txt")
        env_rebase = subprocess.run(
            ["git", "-C", str(self.repo), "rebase", "--continue"],
            env={**os.environ, "GIT_EDITOR": "true"},
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(env_rebase.returncode, 0, env_rebase.stderr)
        self.assertFalse(upstream_update.rebase_in_progress())

        names = upstream_update.export_stack(new_commit, ["0001-change-a.patch"])
        self.assertEqual(names, ["0001-change-a.patch"])


if __name__ == "__main__":
    unittest.main()
