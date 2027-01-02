#!/usr/bin/env python3
"""Unit tests for scripts/atlas_update.py helpers."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import atlas_update


def write_release(mirror: Path, version: str, *, duplicate_usr: bool = False) -> None:
    version_dir = mirror / version
    version_dir.mkdir(parents=True)
    files = []
    payloads = {
        "x86_64/IncusOS_{v}.usr-x86-64.aaaa.raw.gz": b"usr",
        "x86_64/IncusOS_{v}.usr-x86-64-verity.bbbb.raw.gz": b"verity",
        "x86_64/IncusOS_{v}.usr-x86-64-verity-sig.cccc.raw.gz": b"sig",
    }
    names = list(payloads)
    if duplicate_usr:
        names.append("x86_64/IncusOS_{v}.usr-x86-64.dddd.raw.gz")
        payloads[names[-1]] = b"usr2"
    for template in names:
        name = template.format(v=version)
        path = version_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = payloads[template]
        path.write_bytes(data)
        kind = "update-usr"
        if "-verity-sig." in name:
            kind = "update-usr-verity-signature"
        elif "-verity." in name:
            kind = "update-usr-verity"
        files.append(
            {
                "filename": name,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "type": kind,
            }
        )
    (version_dir / "update.json").write_text(
        json.dumps({"version": version, "files": files})
    )
    (mirror / "index.json").write_text(json.dumps({"updates": [{"version": version}]}))


class AtlasUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.mirror = Path(self.tempdir.name) / "mirror"
        self.mirror.mkdir()
        self.version = "202612291926"

    def test_transform_network_config_adds_wired_and_metrics(self):
        config = {
            "interfaces": [
                {
                    "name": "wifi",
                    "hwaddr": "aa:bb:cc:dd:ee:ff",
                    "addresses": ["dhcp4"],
                    "wireless": {"ssid": "HomeNet", "passphrase": "secret"},
                    "firewall_rules": [
                        {"action": "accept", "protocol": "udp", "port": 41641},
                        {
                            "action": "accept",
                            "source": "192.168.1.0/24",
                            "protocol": "tcp",
                            "port": 8096,
                        },
                        {
                            "action": "accept",
                            "source": "192.168.1.0/24",
                            "protocol": "tcp",
                            "port": 443,
                        },
                        {"action": "drop"},
                    ],
                }
            ]
        }
        updated = atlas_update.transform_network_config(config)
        self.assertNotIn("route_metric", config["interfaces"][0])
        self.assertEqual(updated["interfaces"][0]["route_metric"], 600)
        wifi_rules = updated["interfaces"][0]["firewall_rules"]
        self.assertEqual(
            [
                (
                    rule["action"],
                    rule.get("source"),
                    rule.get("protocol"),
                    rule.get("port"),
                )
                for rule in wifi_rules
            ],
            [
                ("accept", None, "udp", 41641),
                ("drop", None, None, None),
            ],
        )
        ethernet = updated["interfaces"][1]
        self.assertEqual(ethernet["name"], "ethernet")
        self.assertEqual(ethernet["hwaddr"], "auto")
        self.assertEqual(ethernet["addresses"], ["dhcp4"])
        self.assertEqual(ethernet["route_metric"], 100)
        self.assertEqual(ethernet["required_for_online"], "no")
        self.assertEqual(
            [rule["action"] for rule in ethernet["firewall_rules"]],
            ["accept", "accept", "accept", "drop"],
        )
        # Idempotent: re-running gives the same document.
        self.assertEqual(atlas_update.transform_network_config(updated), updated)

    def test_transform_network_config_replaces_existing_ethernet_in_place(self):
        config = {
            "interfaces": [
                {
                    "name": "ethernet",
                    "hwaddr": "11:22:33:44:55:66",
                    "addresses": ["dhcp4"],
                },
                {
                    "name": "wifi",
                    "hwaddr": "aa:bb:cc:dd:ee:ff",
                    "wireless": {"ssid": "x", "passphrase": "12345678"},
                },
            ]
        }
        updated = atlas_update.transform_network_config(config)
        self.assertEqual(
            [i["name"] for i in updated["interfaces"]], ["ethernet", "wifi"]
        )
        self.assertEqual(updated["interfaces"][0]["hwaddr"], "auto")
        self.assertEqual(updated["interfaces"][1]["route_metric"], 600)

    def test_validate_local_release_passes_and_is_idempotent(self):
        write_release(self.mirror, self.version)
        update = atlas_update.validate_local_release(self.mirror, self.version)
        self.assertEqual(update["version"], self.version)
        self.assertEqual(atlas_update.latest_local_version(self.mirror), self.version)

    def test_validate_local_release_rejects_bad_payloads(self):
        with self.assertRaises(atlas_update.UpdateError):
            atlas_update.validate_local_release(self.mirror, self.version)

        write_release(self.mirror, self.version, duplicate_usr=True)
        with self.assertRaisesRegex(atlas_update.UpdateError, "artifact mix"):
            atlas_update.validate_local_release(self.mirror, self.version)

    def test_validate_local_release_rejects_tampered_file(self):
        write_release(self.mirror, self.version)
        target = next((self.mirror / self.version / "x86_64").glob("*usr-x86-64.aaaa*"))
        target.write_bytes(b"evil")
        with self.assertRaisesRegex(atlas_update.UpdateError, "size|sha256"):
            atlas_update.validate_local_release(self.mirror, self.version)

    def test_validate_local_release_rejects_unlisted_version(self):
        write_release(self.mirror, self.version)
        with self.assertRaisesRegex(atlas_update.UpdateError, "not listed"):
            atlas_update.validate_local_release(self.mirror, "202612292047")

    def test_parser_requires_subcommand(self):
        parser = atlas_update.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args([])
        args = parser.parse_args(["verify", "--host", "atlas"])
        self.assertEqual(args.func, atlas_update.cmd_verify)
        self.assertEqual(args.host, "atlas")


if __name__ == "__main__":
    unittest.main()
