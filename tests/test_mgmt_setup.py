#!/usr/bin/env python3
"""Tests for management repo hardening and root git hook bypass."""

import importlib.util
import os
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
        self.assertTrue(os.stat(self.bare / "refs" / "remotes").st_mode & 0o020)

    def test_root_git_commands_ignore_active_hooks(self):
        marker = self.tmp / "hook-ran"
        hook = self.bare / "hooks" / "reference-transaction"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hook, 0o755)
        work = self.tmp / "work"
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        subprocess.run(
            ["git", "-C", str(work), "config", "user.email", "t@e"], check=True
        )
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
        self.assertNotIn("chgrp -R deploy /srv/git/homelab.git", text)
        self.assertNotIn("chmod -R g+rwX /srv/git/homelab.git", text)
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

    def test_bare_git_runs_as_deploy_with_safe_directory(self):
        spec = importlib.util.spec_from_file_location(
            "mgmt_lib_bare", ROOT / "mgmt" / "files" / "lib.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with mock.patch.object(mod, "run") as run_mock:
            mod.git(["rev-parse", "refs/heads/main"], cwd=mod.BARE)
        cmd = run_mock.call_args[0][0]
        self.assertEqual(cmd[:5], ["sudo", "-u", "deploy", "--", "env"])
        self.assertIn("HOME=/home/deploy", cmd)
        self.assertIn("core.hooksPath=/dev/null", cmd)
        self.assertIn(f"safe.directory={mod.BARE}", cmd)
        self.assertIn("-C", cmd)
        self.assertIn(str(mod.BARE), cmd)
        self.assertEqual(cmd[-2:], ["rev-parse", "refs/heads/main"])
        self.assertNotIn("git", cmd[:3])

    def test_harden_refuses_commondir_and_unexpected_entries(self):
        commondir = self.bare / "commondir"
        commondir.write_text("/tmp/attacker-common\n")
        p = subprocess.run(
            [str(HARDEN), str(self.bare)],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("commondir", p.stderr)
        commondir.unlink()
        unexpected = self.bare / "unexpected-file"
        unexpected.write_text("x\n")
        p = subprocess.run(
            [str(HARDEN), str(self.bare)],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("unexpected entry", p.stderr)
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(self.bare), "config", "core.hooksPath"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip(),
            "",
        )

    def test_harden_edits_config_file_directly_not_repo_git(self):
        text = HARDEN.read_text()
        self.assertNotIn('-C "$BARE" config', text)
        self.assertIn('git config --file "$BARE/config"', text)
        self.assertNotIn("symbolic-ref HEAD", text)

    def test_harden_replaces_head_via_root_owned_temp_file(self):
        text = HARDEN.read_text()
        self.assertNotIn('> "$BARE/HEAD"', text)
        self.assertIn('mktemp "$BARE/.HEAD.harden.XXXXXX"', text)
        self.assertIn('mv -f "$head_tmp" "$BARE/HEAD"', text)

    def test_root_fetches_use_deploy_upload_pack(self):
        wrapper = ROOT / "mgmt" / "files" / "git-upload-pack-deploy"
        self.assertTrue(wrapper.stat().st_mode & 0o111)
        wtext = wrapper.read_text()
        self.assertIn("sudo -u deploy", wtext)
        self.assertIn("upload-pack", wtext)
        opt = "--upload-pack=/usr/local/lib/homelab-ops/git-upload-pack-deploy"
        for path in (
            ROOT / "scripts" / "reconcile.py",
            ROOT / "mgmt" / "files" / "homelab-reconcile",
            ROOT / "mgmt" / "files" / "homelab_snapshot.py",
        ):
            self.assertIn(opt, path.read_text(), path)
        self.assertIn(
            "--no-write-fetch-head",
            (ROOT / "mgmt" / "files" / "github_sync.py").read_text(),
        )
        self.assertIn(
            "git-upload-pack-deploy",
            (ROOT / "mgmt" / "install.sh").read_text(),
        )


if __name__ == "__main__":
    unittest.main()
