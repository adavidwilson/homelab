#!/usr/bin/env python3
"""Unit tests for publish_update.py release artifact guards."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PUBLISH = load_module("publish_update", ROOT / "scripts" / "publish_update.py")


class PublishGuardTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.out = Path(self.tempdir.name) / "out"
        self.out.mkdir()
        self.version = "202612291926"

    def touch(self, name: str):
        (self.out / name).touch()

    def manifest(self, packages):
        (self.out / f"IncusOS_{self.version}.manifest.json").write_text(
            json.dumps({"packages": [{"name": p} for p in packages]})
        )

    def standard_artifacts(self):
        self.touch(f"IncusOS_{self.version}.usr-x86-64.aaaa1111.raw")
        self.touch(f"IncusOS_{self.version}.usr-x86-64-verity.bbbb2222.raw")
        self.touch(f"IncusOS_{self.version}.usr-x86-64-verity-sig.cccc3333.raw")

    def test_clean_release_passes(self):
        self.standard_artifacts()
        self.manifest(["iwd", "firmware-iwlwifi"])
        PUBLISH.validate_release_artifacts(self.out, self.version)

    def test_duplicate_usr_artifacts_rejected(self):
        self.standard_artifacts()
        self.touch(f"IncusOS_{self.version}.usr-x86-64.dddd4444.raw")
        with self.assertRaises(SystemExit) as ctx:
            PUBLISH.validate_release_artifacts(self.out, self.version)
        self.assertIn("expected exactly one usr image", str(ctx.exception))

    def test_test_package_manifest_rejected(self):
        self.standard_artifacts()
        self.manifest(["iwd", "hostapd"])
        with self.assertRaises(SystemExit) as ctx:
            PUBLISH.validate_release_artifacts(self.out, self.version)
        self.assertIn("test-only packages", str(ctx.exception))

    def test_existing_mirror_release_rejected(self):
        mirror = Path(self.tempdir.name) / "mirror"
        (mirror / self.version).mkdir(parents=True)
        with self.assertRaises(SystemExit) as ctx:
            PUBLISH.ensure_release_absent(mirror, self.version)
        self.assertIn("mirror already contains", str(ctx.exception))
        PUBLISH.ensure_release_absent(mirror, "202612292000")

    def test_prune_mirror_keeps_newest_and_ignores_other_dirs(self):
        mirror = Path(self.tempdir.name) / "mirror"
        for name in ("202612201200", "202612211200", "202612221200"):
            (mirror / name).mkdir(parents=True)
        (mirror / "not-a-release").mkdir()
        (mirror / "index.json").touch()
        PUBLISH.prune_mirror(mirror, 2)
        self.assertEqual(
            sorted(p.name for p in mirror.iterdir()),
            ["202612221200", "index.json", "not-a-release"],
        )
        PUBLISH.prune_mirror(mirror, 1)
        self.assertFalse((mirror / "202612221200").exists())


if __name__ == "__main__":
    unittest.main()
