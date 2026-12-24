#!/usr/bin/env python3
"""Tests for repo bundle contents and bootstrap wiring of mgmt/install.sh."""

import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUNDLE_SCRIPT = ROOT / "scripts" / "make_repo_bundle.py"
BOOTSTRAP = ROOT / "scripts" / "bootstrap.sh"
INSTALL = ROOT / "mgmt" / "install.sh"
FINALIZE = ROOT / "ansible" / "playbooks" / "bootstrap-finalize.yml"


class RepoBundleTests(unittest.TestCase):
    def test_repo_bundle_includes_mgmt_bundle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "root"
            (root / "mgmt" / "files").mkdir(parents=True)
            (root / "mgmt" / "install.sh").write_text("#!/bin/sh\n")
            (root / "mgmt" / "harden_bare_repo.sh").write_text("#!/bin/sh\n")
            (root / "mgmt" / "harden_bare_repo.sh").chmod(0o755)
            (root / "mgmt" / "files" / "lib.py").write_text("# lib\n")
            (root / "mgmt" / "secrets").mkdir()
            (root / "mgmt" / "secrets" / "skip").write_text("nope\n")
            out = Path(td) / "repo.tar.gz"
            subprocess.run(
                [
                    sys.executable,
                    str(BUNDLE_SCRIPT),
                    "--root",
                    str(root),
                    "--out",
                    str(out),
                ],
                check=True,
                capture_output=True,
            )
            with tarfile.open(out) as tar:
                names = set(tar.getnames())
                modes = {m.name: m.mode for m in tar.getmembers()}
            self.assertIn("mgmt/install.sh", names)
            self.assertIn("mgmt/harden_bare_repo.sh", names)
            self.assertIn("mgmt/files/lib.py", names)
            self.assertNotIn("mgmt/secrets/skip", names)
            self.assertTrue(modes["mgmt/harden_bare_repo.sh"] & 0o111)


class BootstrapWiringTests(unittest.TestCase):
    def test_bootstrap_generates_deploy_key_and_runs_install(self):
        text = BOOTSTRAP.read_text()
        self.assertIn('-C hermes-homelab-deploy -f "$BOOT/deploy_ed25519"', text)
        self.assertIn(
            'incus file push "$BOOT/deploy_ed25519.pub" mgmt/root/deploy_ed25519.pub',
            text,
        )
        self.assertIn(
            "/srv/homelab/mgmt/install.sh --deploy-pubkey /root/deploy_ed25519.pub --no-start",
            text,
        )
        self.assertIn("/home/hermes/.ssh/mgmt_deploy_ed25519", text)
        self.assertIn('-e "ansible_ssh_private_key_file=$BOOT/hermes_ed25519"', text)

    def test_install_supports_no_start_and_avoids_enable_now(self):
        text = INSTALL.read_text()
        self.assertIn("--no-start", text)
        self.assertIn("START_TIMERS=0", text)
        self.assertIn('if [ "$START_TIMERS" = 1 ]; then', text)
        self.assertNotIn("enable --now", text)

    def test_bootstrap_finalize_starts_both_timers(self):
        text = FINALIZE.read_text()
        self.assertIn("homelab-reconcile.timer", text)
        self.assertIn("homelab-github-sync.timer", text)
        self.assertIn("loop:", text)

    def test_bootstrap_skips_hermes_key_copy_when_disabled_uses_file_push(self):
        text = BOOTSTRAP.read_text()
        self.assertIn("ENABLE_HERMES=", text)
        self.assertIn("skipping Hermes deploy key copy", text)
        self.assertIn('incus file push "$BOOT/deploy_ed25519"', text)
        self.assertIn("hermes/tmp/mgmt-deploy-ed25519", text)
        self.assertIn(
            "install -m 600 -o hermes -g hermes /tmp/mgmt-deploy-ed25519 "
            "/home/hermes/.ssh/mgmt_deploy_ed25519",
            text,
        )
        self.assertNotIn("scp ", text)
        self.assertNotIn("StrictHostKeyChecking", text)


if __name__ == "__main__":
    unittest.main()
