#!/usr/bin/env python3
"""Unit tests for the torq role helper and catalog wiring."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import render_config

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


def load_extractor():
    spec = importlib.util.spec_from_file_location(
        "extract_torq",
        ROOT / "ansible" / "roles" / "torq" / "files" / "extract_torq.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def layer_bytes(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def write_layout(root: Path, layers: list[bytes]) -> None:
    blobs = root / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    descriptors = []
    manifest = {"schemaVersion": 2, "layers": []}
    for data in layers:
        digest = hashlib.sha256(data).hexdigest()
        (blobs / digest).write_bytes(data)
        manifest["layers"].append({"digest": f"sha256:{digest}", "size": len(data)})
        descriptors.append(digest)
    manifest_data = json.dumps(manifest).encode()
    manifest_digest = hashlib.sha256(manifest_data).hexdigest()
    (blobs / manifest_digest).write_bytes(manifest_data)
    (root / "index.json").write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": f"sha256:{manifest_digest}",
                        "size": len(manifest_data),
                    }
                ],
            }
        )
    )


class TorqExtractorTests(unittest.TestCase):
    def setUp(self):
        self.extract_torq = load_extractor()
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)

    def test_extracts_binary_from_a_later_layer(self):
        layout = self.root / "image"
        base = layer_bytes({"usr/bin/base": b"base"})
        binary = layer_bytes({"torq": b"torq-binary"})
        write_layout(layout, [base, binary])
        output = self.root / "torq"
        rc = self.extract_torq.main(["extract", str(layout), str(output)])
        self.assertEqual(rc, 0)
        self.assertEqual(output.read_bytes(), b"torq-binary")

    def test_missing_binary_fails(self):
        layout = self.root / "image"
        write_layout(layout, [layer_bytes({"usr/bin/base": b"base"})])
        rc = self.extract_torq.main(["extract", str(layout), str(self.root / "torq")])
        self.assertNotEqual(rc, 0)
        self.assertFalse((self.root / "torq").exists())


class TorqCatalogTests(unittest.TestCase):
    def test_torq_firewall_allows_only_caddy(self):
        cfg = {
            "guests": {
                "management": {"role": "management", "ipv4": "10.10.0.2"},
                "caddy": {"role": "caddy", "ipv4": "10.10.0.10"},
                "torq": {"role": "torq", "ipv4": "10.10.0.31"},
            }
        }
        rules = render_config.firewall_rules_for("torq", cfg["guests"]["torq"], cfg)
        self.assertEqual(
            rules,
            [
                {
                    "proto": "tcp",
                    "port": 8080,
                    "source": "10.10.0.10/32",
                    "comment": "Caddy proxy only",
                }
            ],
        )

    @unittest.skipIf(yaml is None, "PyYAML unavailable")
    def test_catalog_entry_is_tailnet_only_http_service(self):
        cfg = yaml.safe_load((ROOT / "config" / "homelab.yaml").read_text())
        guest = cfg["guests"]["torq"]
        self.assertEqual(guest["role"], "torq")
        self.assertEqual(guest["ipv4"], "10.10.0.31")
        service = next(svc for svc in cfg["http_services"] if svc.get("name") == "torq")
        self.assertEqual(service["guest"], "torq")
        self.assertEqual(service["backend_port"], 8080)
        self.assertEqual(service["health_path"], "/healthz")
        self.assertNotIn("lan_https_port", service)


if __name__ == "__main__":
    unittest.main()
