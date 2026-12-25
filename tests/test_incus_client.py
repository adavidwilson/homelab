#!/usr/bin/env python3
"""The Incus client and restic binaries used by tooling must be pinned."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ToolPinTests(unittest.TestCase):
    def test_versions_lock_pins_matching_incus_client(self):
        text = (ROOT / "versions.lock").read_text()
        version = re.search(r"^INCUS_VERSION=(.+)$", text, re.MULTILINE)
        sha = re.search(r"^INCUS_CLIENT_SHA256=(.+)$", text, re.MULTILINE)
        self.assertIsNotNone(version)
        self.assertIsNotNone(sha)
        self.assertEqual(version.group(1), "7.8.0")
        self.assertRegex(sha.group(1), r"^[0-9a-f]{64}$")
        self.assertEqual(len(re.findall(r"^INCUS_VERSION=", text, re.MULTILINE)), 1)

    def test_versions_lock_pins_restic(self):
        text = (ROOT / "versions.lock").read_text()
        version = re.search(r"^RESTIC_VERSION=(.+)$", text, re.MULTILINE)
        sha = re.search(r"^RESTIC_SHA256=(.+)$", text, re.MULTILINE)
        self.assertIsNotNone(version)
        self.assertIsNotNone(sha)
        self.assertEqual(version.group(1), "0.20.0")
        self.assertRegex(sha.group(1), r"^[0-9a-f]{64}$")

    def test_management_role_installs_pinned_binaries_not_apt_incus(self):
        text = (ROOT / "ansible/roles/management/tasks/main.yml").read_text()
        self.assertIn("bin.linux.incus.x86_64", text)
        self.assertIn("incus_client_sha256", text)
        self.assertIn("restic_{{ restic_version }}_linux_amd64.bz2", text)
        self.assertIn("restic_sha256", text)
        self.assertRegex(text, r"name: incus-client\n\s+state: absent")
        self.assertNotRegex(text, r"^\s+- incus-client$")

    def test_render_passes_tool_pins_to_roles(self):
        text = (ROOT / "scripts/render_config.py").read_text()
        self.assertIn('"incus_version"', text)
        self.assertIn('"incus_client_sha256"', text)
        self.assertIn('"restic_version"', text)
        self.assertIn('"restic_sha256"', text)

    def test_mgmt_install_updates_pinned_binaries(self):
        text = (ROOT / "mgmt/install.sh").read_text()
        self.assertIn("bin.linux.incus.x86_64", text)
        self.assertIn("INCUS_CLIENT_SHA256", text)
        self.assertIn("apt-get remove -y -qq incus-client", text)
        self.assertIn("restic_${RESTIC_VERSION}_linux_amd64.bz2", text)
        self.assertIn("RESTIC_SHA256", text)

    def test_toolchain_installs_pinned_binaries(self):
        provision = (ROOT / "env/toolchain/provision-debian.sh").read_text()
        self.assertIn("bin.linux.incus.x86_64", provision)
        self.assertIn("INCUS_CLIENT_SHA256", provision)
        self.assertIn("restic_${RESTIC_VERSION}_linux_amd64.bz2", provision)
        self.assertIn("RESTIC_SHA256", provision)
        for name in ("apt-packages.light.txt", "apt-packages.builder.txt"):
            lines = (ROOT / "env/toolchain" / name).read_text().splitlines()
            self.assertNotIn("incus-client", [line.strip() for line in lines], name)
        common = (ROOT / "env/toolchain/apt-packages.common.txt").read_text()
        self.assertIn("bzip2", common.splitlines())


if __name__ == "__main__":
    unittest.main()
