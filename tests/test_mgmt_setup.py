#!/usr/bin/env python3
"""Tests for management repo hardening and root git hook bypass."""

import importlib.util
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HARDEN = ROOT / "mgmt" / "harden_bare_repo.sh"
INSTALL = ROOT / "mgmt" / "install.sh"


class HardenBareRepoTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = Path(self.td.name)
        self.bare = self.tmp / "homelab.git"
        subprocess.run(["git", "init", "--bare", "-q", str(self.bare)], check=True)
        user = subprocess.run(
            ["id", "-un"], capture_output=True, text=True, check=True
        ).stdout.strip()
        group = subprocess.run(
            ["id", "-gn"], capture_output=True, text=True, check=True
        ).stdout.strip()
        self.env = dict(
            os.environ,
            HOMELAB_REPO_OWNER=user,
            HOMELAB_REPO_ROOT_GROUP=group,
            HOMELAB_REPO_DEPLOY_USER=user,
            HOMELAB_REPO_DEPLOY_GROUP=group,
        )

    def tearDown(self):
        self.td.cleanup()

    def run_harden(self):
        subprocess.run(
            [str(HARDEN), str(self.bare)], env=self.env, check=True, capture_output=True
        )

    def test_config_and_hooks_are_not_group_or_other_writable(self):
        self.run_harden()
        config = subprocess.run(
            ["git", "-C", str(self.bare), "config", "core.hooksPath"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(config, "/dev/null")
        shared = subprocess.run(
            ["git", "-C", str(self.bare), "config", "core.sharedRepository"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(shared, "group")
        for key, value in (
            ("receive.autogc", "false"),
            ("maintenance.auto", "false"),
            ("gc.auto", "0"),
        ):
            got = subprocess.run(
                ["git", "-C", str(self.bare), "config", key],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(got, value, key)
        head = subprocess.run(
            ["git", "-C", str(self.bare), "symbolic-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(head, "refs/heads/main")
        for path in (self.bare / "config", self.bare / "hooks"):
            self.assertEqual(os.stat(path).st_mode & 0o022, 0, path)
        self.assertTrue(os.stat(self.bare).st_mode & stat.S_ISVTX)
        self.assertTrue(os.stat(self.bare).st_mode & 0o020)
        for path in (self.bare / "hooks").iterdir():
            if path.is_file():
                self.assertEqual(os.stat(path).st_mode & 0o022, 0, path)
        for path in (self.bare / "objects", self.bare / "refs" / "heads"):
            self.assertTrue(os.stat(path).st_mode & 0o020, path)

    def test_root_git_commands_ignore_active_hooks(self):
        marker = self.tmp / "hook-ran"
        hook = self.bare / "hooks" / "reference-transaction"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hook, 0o755)
        work = self.tmp / "work"
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "t@e"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "T"], check=True)
        (work / "f").write_text("x\n")
        subprocess.run(["git", "-C", str(work), "add", "f"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-qm", "x"], check=True)
        self.run_harden()
        sha = subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(self.bare),
                "fetch",
                "-q",
                str(work),
                f"{sha}:refs/heads/test",
            ],
            check=True,
        )
        self.assertFalse(marker.exists())

    def test_install_uses_hardening_script_not_recursive_deploy_chown(self):
        text = INSTALL.read_text()
        self.assertIn('"$BUNDLE/harden_bare_repo.sh" /srv/git/homelab.git', text)
        self.assertNotIn('chgrp -R deploy /srv/git/homelab.git', text)
        self.assertNotIn('chmod -R g+rwX /srv/git/homelab.git', text)
        self.assertIn("core.hooksPath=/dev/null", HARDEN.read_text())

    def test_root_git_helper_forces_hooks_path(self):
        spec = importlib.util.spec_from_file_location(
            "mgmt_lib", ROOT / "mgmt" / "files" / "lib.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with mock.patch.object(mod, "run") as run_mock:
            mod.git(["status"], cwd="/tmp/repo")
        cmd = run_mock.call_args[0][0]
        self.assertEqual(cmd[:2], ["git", "-c"])
        self.assertEqual(cmd[2], "core.hooksPath=/dev/null")
        self.assertEqual(cmd[3:5], ["-C", "/tmp/repo"])
        self.assertEqual(cmd[5:], ["status"])


if __name__ == "__main__":
    unittest.main()
