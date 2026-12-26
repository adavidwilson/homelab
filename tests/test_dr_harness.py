#!/usr/bin/env python3
"""Unit tests for offline DR harness helpers."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT / "scripts"))


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HARNESS = load_module("atlas_dr_e2e_harness", ROOT / "scripts" / "test_dr_e2e.py")


class HarnessHelperTests(unittest.TestCase):
    def test_test_site_env_is_offline_and_uses_internal_tls(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "site.env"
            HARNESS.make_test_site_env(path, full=True)
            text = path.read_text()
            self.assertIn("LAB_DOMAIN=lab.test", text)
            self.assertIn("CADDY_ACME_MODE=internal", text)
            self.assertIn("ENABLE_HERMES=true", text)
            self.assertNotIn("lab.example.com", text)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            HARNESS.make_test_site_env(path, full=False)
            self.assertIn("ENABLE_HERMES=false", path.read_text())

    def test_last_json_skips_target_setup_instructions(self):
        text = "Target setup block\n  sudo adduser ...\n\n" + json.dumps(
            {"status": "ready", "name": "odroid"}, indent=2
        )
        self.assertEqual(HARNESS.last_json(text), {"status": "ready", "name": "odroid"})

    def test_expected_guests_full_includes_hermes(self):
        self.assertIn("hermes", HARNESS.expected_guests(True))
        self.assertNotIn("hermes", HARNESS.expected_guests(False))
        self.assertIn("test-app", HARNESS.expected_guests(False))

    def test_parser_supports_fixture_and_acceptance_modes(self):
        args = HARNESS.build_parser().parse_args(
            ["--image", "img", "--prepare-fixture", "--full"]
        )
        self.assertTrue(args.prepare_fixture)
        self.assertTrue(args.full)
        args = HARNESS.build_parser().parse_args(["--image", "img", "--full"])
        self.assertFalse(args.prepare_fixture)
        self.assertTrue(args.full)

    def test_load_fixture_requires_matching_full_flag_and_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("target.img", "vars", "tpm", "seed", "image"):
                (root / name).write_text("x")
            meta = {
                "full": True,
                "target_img": str(root / "target.img"),
                "vars_file": str(root / "vars"),
                "tpm_state": str(root / "tpm"),
                "seed": str(root / "seed"),
                "image": str(root / "image"),
            }
            (root / "fixture.json").write_text(json.dumps(meta))
            self.assertTrue(HARNESS.load_fixture(root, True)["full"])
            with self.assertRaises(HARNESS.HarnessError):
                HARNESS.load_fixture(root, False)
            (root / "seed").unlink()
            with self.assertRaises(HARNESS.HarnessError):
                HARNESS.load_fixture(root, True)

    def test_verify_offline_rejects_internet_path_and_wrong_site_env(self):
        def run_factory(site_text, internet=False):
            def fake_exec(env, guest, cmd, **kwargs):
                if cmd[:2] == ["python3", "-c"]:
                    return SimpleNamespace(
                        returncode=0 if internet else 1, stdout="", stderr=""
                    )
                return SimpleNamespace(returncode=0, stdout=site_text, stderr="")

            return fake_exec

        good_site = "LAB_DOMAIN=lab.test\nCADDY_ACME_MODE=internal\n"
        with mock.patch.object(
            HARNESS, "incus_exec", side_effect=run_factory(good_site)
        ):
            HARNESS.verify_offline({})
        with (
            mock.patch.object(
                HARNESS,
                "incus_exec",
                side_effect=run_factory(good_site, internet=True),
            ),
            self.assertRaises(HARNESS.HarnessError),
        ):
            HARNESS.verify_offline({})
        with (
            mock.patch.object(
                HARNESS,
                "incus_exec",
                side_effect=run_factory(
                    "LAB_DOMAIN=lab.test\nCADDY_ACME_MODE=staging\n"
                ),
            ),
            self.assertRaises(HARNESS.HarnessError),
        ):
            HARNESS.verify_offline({})

    def test_write_proxy_uses_socat_relay(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "proxy.sh"
            HARNESS.write_proxy(path)
            self.assertIn("socat - TCP:127.0.0.1:22", path.read_text())
            self.assertTrue(path.stat().st_mode & 0o111)

    def test_free_port_returns_bindable_port(self):
        port = HARNESS.free_port()
        self.assertIsInstance(port, int)
        self.assertGreater(port, 0)


if __name__ == "__main__":
    unittest.main()
