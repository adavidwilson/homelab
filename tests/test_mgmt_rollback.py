#!/usr/bin/env python3
"""Regression tests for mgmt rollback dirty-marker handling."""

import contextlib
import hashlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load_modules():
    lib_spec = importlib.util.spec_from_file_location(
        "homelab_mgmt_lib", ROOT / "mgmt" / "files" / "lib.py"
    )
    lib = importlib.util.module_from_spec(lib_spec)
    lib_spec.loader.exec_module(lib)
    sys.modules["lib"] = lib
    rb_spec = importlib.util.spec_from_file_location(
        "homelab_mgmt_rollback", ROOT / "mgmt" / "files" / "homelab_rollback.py"
    )
    rb = importlib.util.module_from_spec(rb_spec)
    rb_spec.loader.exec_module(rb)
    return lib, rb


LIB, ROLLBACK = load_modules()


class RollbackDirtyMarkerTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = Path(self.td.name)
        self.repo = self.tmp / "repo"
        (self.repo / "tofu").mkdir(parents=True)
        (self.repo / "tofu" / "terraform.tfstate").write_text("{}\n")
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.dirty = self.state / "reconcile-dirty"
        self.dirty.write_text("b" * 40 + "\n")
        self.change_dir = self.tmp / "changes" / "20261223T000000Z-bbbbbbbb"
        self.change_dir.mkdir(parents=True)
        self.backup = self.change_dir / "terraform.tfstate.baseline"
        self.backup.write_text('{"version":4}\n')
        self.saved = {
            k: getattr(ROLLBACK, k)
            for k in ("REPO", "STATE", "STATUS", "run", "git", "git_out", "log")
        }
        ROLLBACK.REPO = self.repo
        ROLLBACK.STATE = self.state
        ROLLBACK.STATUS = self.state / "reconcile-status.json"
        ROLLBACK.log = lambda msg: None
        self.baseline = "a" * 40
        self.change = "b" * 40
        self.health = {"incus_api": "pass"}
        self.health_rc = 0

        def fake_run(cmd, **kwargs):
            joined = " ".join(str(c) for c in cmd)
            if "health_checks.py" in joined:
                return SimpleNamespace(
                    returncode=self.health_rc,
                    stdout=__import__("json").dumps(self.health),
                    stderr="",
                )
            if "tofu" in cmd and "show" in cmd:
                return SimpleNamespace(
                    returncode=0, stdout='{"resource_changes": []}', stderr=""
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_git_out(args, cwd=None):
            if args[:2] == ["rev-parse", "--abbrev-ref"]:
                return "main"
            return self.baseline

        ROLLBACK.run = fake_run
        ROLLBACK.git = lambda args, cwd=None, check=True: SimpleNamespace(
            returncode=0, stdout="", stderr=""
        )
        ROLLBACK.git_out = fake_git_out
        self.manifest = {
            "id": "20261223T000000Z-bbbbbbbb",
            "status": "active",
            "baseline_commit": self.baseline,
            "change_commit": self.change,
            "created_instances": [],
            "modified_guests": [],
            "snapshots": {},
            "state_backup": {
                "path": str(self.backup),
                "sha256": hashlib.sha256(self.backup.read_bytes()).hexdigest(),
            },
            "caddy": None,
        }
        self.manifest_path = self.change_dir / "manifest.json"

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(ROLLBACK, k, v)
        self.td.cleanup()

    def run_impl(self):
        with (
            mock.patch.object(ROLLBACK, "state_guest_names", return_value=[]),
            mock.patch.object(ROLLBACK, "incus_guests", return_value=[]),
            mock.patch.object(ROLLBACK, "incus_exists", return_value=False),
            mock.patch.object(ROLLBACK, "write_applied_commit"),
            mock.patch.object(
                ROLLBACK, "read_applied_commit", return_value=self.baseline
            ),
            mock.patch.object(ROLLBACK, "PROTECTED", set()),
            mock.patch.object(ROLLBACK.time, "sleep", return_value=None),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return ROLLBACK.main_impl(
                self.manifest["id"],
                self.manifest_path,
                self.manifest,
                self.change_dir,
                self.backup,
            )

    def test_successful_rollback_clears_dirty_marker(self):
        self.run_impl()
        self.assertFalse(self.dirty.exists())
        self.assertEqual(
            __import__("json").loads(ROLLBACK.STATUS.read_text())["state"],
            "rolled_back",
        )

    def test_degraded_health_rollback_keeps_dirty_marker(self):
        self.health_rc = 1
        self.health = {"incus_api": "fail"}
        with self.assertRaises(SystemExit):
            self.run_impl()
        self.assertTrue(self.dirty.exists())

    def test_failed_rollback_keeps_dirty_marker(self):
        self.manifest["state_backup"]["sha256"] = "0" * 64
        with self.assertRaises(RuntimeError):
            self.run_impl()
        self.assertTrue(self.dirty.exists())


if __name__ == "__main__":
    unittest.main()
