#!/usr/bin/env python3
"""Unit tests for health_checks.py catalog coverage and Hermes host-key pin."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "homelab_health_checks", ROOT / "scripts" / "health_checks.py"
)
hc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hc)


class CatalogCoverageTests(unittest.TestCase):
    def test_missing_catalog_guest_fails(self):
        checks = hc.catalog_guest_checks({"mgmt": "RUNNING"}, ["mgmt", "ghost"])
        self.assertEqual(checks["guest_mgmt"], "pass")
        self.assertEqual(checks["guest_ghost"], "fail")

    def test_stopped_catalog_guest_fails(self):
        checks = hc.catalog_guest_checks({"mgmt": "STOPPED"}, ["mgmt"])
        self.assertEqual(checks["guest_mgmt"], "fail")

    def test_all_running_catalog_guests_pass(self):
        checks = hc.catalog_guest_checks({"mgmt": "RUNNING"}, ["mgmt"])
        self.assertTrue(all(v == "pass" for v in checks.values()))


class HermesHostKeyTests(unittest.TestCase):
    def test_first_scan_pins_and_later_scan_verifies(self):
        line = "10.10.0.40 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey"
        with tempfile.TemporaryDirectory() as td:
            pin = Path(td) / "hermes_ssh_host_key.pub"
            with mock.patch.object(hc, "sh", return_value=(0, line + "\n", "")):
                self.assertTrue(hc.verify_hermes_host_key(pin))
            self.assertEqual(pin.read_text().strip(), line)
            self.assertEqual(pin.stat().st_mode & 0o777, 0o600)
            with mock.patch.object(hc, "sh", return_value=(0, line + "\n", "")):
                self.assertTrue(hc.verify_hermes_host_key(pin))

    def test_changed_host_key_fails_without_overwriting_pin(self):
        old = "10.10.0.40 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOldKey"
        new = "10.10.0.40 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINewKey"
        with tempfile.TemporaryDirectory() as td:
            pin = Path(td) / "hermes_ssh_host_key.pub"
            with mock.patch.object(hc, "sh", return_value=(0, old + "\n", "")):
                self.assertTrue(hc.verify_hermes_host_key(pin))
            with mock.patch.object(hc, "sh", return_value=(0, new + "\n", "")):
                self.assertFalse(hc.verify_hermes_host_key(pin))
            self.assertEqual(pin.read_text().strip(), old)

    def test_ssh_uses_pinned_host_key_strictly(self):
        line = "10.10.0.40 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey"
        commands = []

        def fake_sh(cmd, timeout=60):
            commands.append(list(cmd))
            if cmd[:2] == ["incus", "list"]:
                return 0, "hermes,RUNNING\n", ""
            if cmd[0] == "ssh":
                return (
                    0,
                    "ssh=active\nvnc=active\nssh_listener=1\n"
                    "vnc_listener=1\nagent=1\n",
                    "",
                )
            return 1, "", ""

        with mock.patch.object(hc, "sh", side_effect=fake_sh), mock.patch.object(
            hc, "load_catalog_guests", return_value=["hermes"]
        ), mock.patch.object(hc, "verify_hermes_host_key", return_value=True), mock.patch(
            "sys.stdout"
        ):
            rc = hc.main()
        ssh_cmd = next(c for c in commands if c[0] == "ssh")
        self.assertIn("StrictHostKeyChecking=yes", ssh_cmd)
        self.assertIn(f"UserKnownHostsFile={hc.HERMES_HOST_KEY_FILE}", ssh_cmd)
        self.assertIn("HostKeyAlgorithms=ssh-ed25519", ssh_cmd)
        self.assertNotIn("StrictHostKeyChecking=no", ssh_cmd)
        self.assertEqual(rc, 1)  # monitoring is absent in this isolated test


if __name__ == "__main__":
    unittest.main()
