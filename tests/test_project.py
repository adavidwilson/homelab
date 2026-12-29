#!/usr/bin/env python3
"""Host-side project validation tests (no hardware required).

Run: python3 -m unittest discover -s tests -v
"""

import importlib.util
import os
import shutil
import stat
import struct
import sys
import tarfile
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gpt

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


def load_make_seed():
    spec = importlib.util.spec_from_file_location(
        "make_seed", ROOT / "scripts" / "make_seed.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


make_seed = load_make_seed()


def build_synthetic_raw(path, sector_size=512, partitions=None):
    """Create a small valid GPT raw image with given (label, offset_mib, size_mib)."""
    partitions = partitions or [("esp", 1, 2), ("seed-data", 3, 1)]
    disk_guid = bytes(range(16))
    entries = []
    for label, off_mib, size_mib in partitions:
        entry = bytearray(128)
        entry[0:16] = uuid.UUID("c12a7328-f81f-11d2-ba4b-00a0c93ec93b").bytes_le
        entry[16:32] = os.urandom(16)
        first = off_mib * 1024 * 1024 // sector_size
        last = first + (size_mib * 1024 * 1024 // sector_size) - 1
        struct.pack_into("<QQQ", entry, 32, first, last, 0)
        name = label.encode("utf-16-le")
        entry[56 : 56 + len(name)] = name
        entries.append(gpt.Partition(bytes(entry), 128))

    entries_raw = gpt._build_entries(entries, 128, 128)
    entries_sectors = (128 * 128 + sector_size - 1) // sector_size
    last_off = (
        max((off_mib + size_mib) for _, off_mib, size_mib in partitions) * 1024 * 1024
    )
    backup_entries_lba = (last_off + sector_size - 1) // sector_size + 1
    backup_lba = backup_entries_lba + entries_sectors
    total_sectors = backup_lba + 1
    total_size = total_sectors * sector_size

    with open(path, "wb") as f:
        f.truncate(total_size)
        f.seek(0)
        f.write(gpt._protective_mbr(total_sectors, sector_size))
        if sector_size > 512:
            f.seek(sector_size - 512)
            f.write(b"\0" * (sector_size - 512))
        gpt._write_gpt_at(
            f,
            sector_size,
            2,
            entries_raw,
            1,
            backup_lba,
            2 + entries_sectors,
            backup_entries_lba - 1,
            disk_guid,
            128,
            128,
        )
        gpt._write_gpt_at(
            f,
            sector_size,
            backup_entries_lba,
            entries_raw,
            backup_lba,
            1,
            2 + entries_sectors,
            backup_entries_lba - 1,
            disk_guid,
            128,
            128,
        )
        for i, (label, off_mib, size_mib) in enumerate(partitions):
            # Marker at the start of each partition, zero-filled remainder.
            f.seek(off_mib * 1024 * 1024)
            f.write(bytes([0x41 + i]) * 16)


class GPTTests(unittest.TestCase):
    def test_raw_to_iso_preserves_layout_and_data(self):
        with tempfile.TemporaryDirectory() as td:
            raw = Path(td) / "in.raw"
            iso = Path(td) / "out.iso"
            build_synthetic_raw(raw)

            g_raw = gpt.GPT(raw, 512)
            self.assertEqual([p.name for p in g_raw.partitions], ["esp", "seed-data"])
            self.assertEqual(g_raw.partition_bytes(g_raw.partitions[0])[0], 1024 * 1024)

            gpt.write_iso_from_raw(raw, iso, 2048)
            g = gpt.GPT(iso, 2048)
            self.assertEqual([p.name for p in g.partitions], ["esp", "seed-data"])
            for pr, pi in zip(g_raw.partitions, g.partitions):
                self.assertEqual(pr.type_guid, pi.type_guid)
                self.assertEqual(pr.unique_guid, pi.unique_guid)
                self.assertEqual(pr.first_lba * 512, pi.first_lba * 2048)
                self.assertEqual(pr.sectors * 512, pi.sectors * 2048)
            self.assertEqual(g.disk_guid, g_raw.disk_guid)
            with open(raw, "rb") as f:
                f.seek(1024 * 1024)
                orig_esp = f.read(1024 * 1024)
            with open(iso, "rb") as f:
                f.seek(1024 * 1024)
                self.assertEqual(f.read(1024 * 1024), orig_esp)
            self.assertEqual(orig_esp[:16], b"A" * 16)

    def test_seed_injection(self):
        import inject_seed

        with tempfile.TemporaryDirectory() as td:
            raw = Path(td) / "in.raw"
            build_synthetic_raw(raw, partitions=[("esp", 1, 2), ("seed-data", 3, 1)])
            seed = Path(td) / "seed.tar"
            payload = b"test seed content!" * 10
            seed.write_bytes(payload)
            inject_seed.inject(raw, seed, 512)
            self.assertEqual(inject_seed.read_seed(raw, 512), payload)

            iso = Path(td) / "out.iso"
            gpt.write_iso_from_raw(raw, iso, 2048)
            seed2 = Path(td) / "seed2.tar"
            payload2 = b"iso seed" * 5
            seed2.write_bytes(payload2)
            inject_seed.inject(iso, seed2, 2048)
            self.assertEqual(inject_seed.read_seed(iso, 2048), payload2)


def make_temp_secrets(td: Path):
    secrets = td / "secrets"
    secrets.mkdir()
    (secrets / "wifi-ssid").write_text("RealNet-5G\n")
    (secrets / "wifi-password").write_text("real-secret-passphrase\n")
    (secrets / "tailscale-authkey").write_text("tskey-auth-real-123\n")
    keys = td / "keys"
    keys.mkdir()
    (keys / "admin-client.crt").write_text(
        "-----BEGIN CERTIFICATE-----\nFAKECERT\n-----END CERTIFICATE-----\n"
    )
    (keys / "update-ca.crt").write_text(
        "-----BEGIN CERTIFICATE-----\nFAKEUPDATECA\n-----END CERTIFICATE-----\n"
    )
    site = td / "site.env"
    site.write_text(
        "SITE_HOSTNAME=testhost\nSITE_TIMEZONE=UTC\nLAB_DOMAIN=lab.example.test\n"
        "UPDATE_SERVER_URL=https://updates.example.test/os\nUPDATE_CHANNEL=custom\n"
    )
    return secrets, keys, site


class SeedTests(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp())
        self._orig = (make_seed.SECRETS, make_seed.KEYS, make_seed.SITE_ENV)
        secrets, keys, site = make_temp_secrets(self.td)
        make_seed.SECRETS = secrets
        make_seed.KEYS = keys
        make_seed.SITE_ENV = site

    def tearDown(self):
        make_seed.SECRETS, make_seed.KEYS, make_seed.SITE_ENV = self._orig
        shutil.rmtree(self.td, ignore_errors=True)

    def render(self, mode, out, allow=True):
        rc = 0
        old = sys.argv
        try:
            sys.argv = ["make_seed.py", "--mode", mode, "--out", str(out)]
            if allow:
                sys.argv.append("--allow-placeholder")
            make_seed.main()
        except SystemExit as e:
            rc = e.code or 0
        finally:
            sys.argv = old
        return rc

    def read_tar(self, path):
        with tarfile.open(path) as t:
            return {
                m.name: t.extractfile(m).read().decode()
                for m in t.getmembers()
                if m.isfile()
            }

    def test_test_wired_seed_no_secrets(self):
        out = self.td / "tw.tar"
        self.assertEqual(self.render("test-wired", out, allow=False), 0)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        files = self.read_tar(out)
        self.assertIn("install.yaml", files)
        self.assertIn("probe.yaml", files)
        self.assertNotIn("wifi.yaml", files)
        self.assertNotIn("real-secret-passphrase", str(files))
        self.assertNotIn("tskey-auth-real-123", str(files))
        if yaml:
            net = yaml.safe_load(files["network.yaml"])
            self.assertEqual(net["interfaces"][0]["hwaddr"], make_seed.TEST_WIRED_MAC)
            self.assertEqual(net["dns"]["hostname"], "testhost")
            inst = yaml.safe_load(files["install.yaml"])
            self.assertTrue(inst["force_reboot"])
            self.assertNotIn("security", inst)

    def test_test_wifi_seed(self):
        out = self.td / "tfw.tar"
        self.assertEqual(self.render("test-wifi", out, allow=False), 0)
        files = self.read_tar(out)
        self.assertIn("wifi.yaml", files)
        if yaml:
            wifi = yaml.safe_load(files["wifi.yaml"])
            self.assertEqual(wifi["interfaces"][0]["ssid"], make_seed.TEST_WIFI_SSID)
            self.assertEqual(
                wifi["interfaces"][0]["passphrase"], make_seed.TEST_WIFI_PSK
            )
            net = yaml.safe_load(files["network.yaml"])
            iface = net["interfaces"][0]
            self.assertEqual(iface["hwaddr"], "auto")
            self.assertIsNone(iface.get("wireless"))
            actions = [r["action"] for r in iface["firewall_rules"]]
            self.assertEqual(actions, ["accept", "accept", "drop"])
            self.assertEqual(iface["firewall_rules"][0]["protocol"], "udp")
            self.assertEqual(iface["firewall_rules"][0]["port"], 41641)
            self.assertEqual(iface["firewall_rules"][1]["protocol"], "tcp")
            self.assertEqual(iface["firewall_rules"][1]["port"], 8096)
            self.assertEqual(iface["firewall_rules"][1]["source"], "192.168.1.0/24")
            self.assertIn("wifi_test: true", files["probe.yaml"])
            kernel = yaml.safe_load(files["kernel.yaml"])
            self.assertEqual(kernel["console"][0]["device"], "/dev/ttyS0")

    def test_real_seed(self):
        out = self.td / "real.tar"
        self.assertEqual(
            self.render("real", out, allow=False), 0
        )  # temp secrets are real-looking
        files = self.read_tar(out)
        if yaml:
            wifi = yaml.safe_load(files["wifi.yaml"])
            self.assertEqual(wifi["interfaces"][0]["ssid"], "RealNet-5G")
            self.assertEqual(
                wifi["interfaces"][0]["passphrase"], "real-secret-passphrase"
            )
            net = yaml.safe_load(files["network.yaml"])
            self.assertEqual(net["interfaces"][0]["hwaddr"], "auto")
            self.assertEqual(net["interfaces"][0]["route_metric"], 600)
            self.assertEqual(
                [r["action"] for r in net["interfaces"][0]["firewall_rules"]],
                ["accept", "accept", "drop"],
            )
            eth = net["interfaces"][1]
            self.assertEqual(eth["name"], "ethernet")
            self.assertEqual(eth["hwaddr"], "auto")
            self.assertEqual(eth["addresses"], ["dhcp4"])
            self.assertEqual(eth["route_metric"], 100)
            self.assertEqual(eth["required_for_online"], "no")
            self.assertEqual(
                [
                    (r["action"], r.get("source"), r.get("protocol"), r.get("port"))
                    for r in eth["firewall_rules"]
                ],
                [
                    ("accept", "192.168.0.0/16", "tcp", 8443),
                    ("accept", "10.0.0.0/8", "tcp", 8443),
                    ("accept", "172.16.0.0/12", "tcp", 8443),
                    ("drop", None, None, None),
                ],
            )
            svc = yaml.safe_load(files["services.yaml"])
            self.assertTrue(svc["tailscale"]["enabled"])
            self.assertEqual(svc["tailscale"]["port"], 41641)
            self.assertEqual(svc["tailscale"]["advertised_routes"], ["10.10.0.0/24"])
            upd = yaml.safe_load(files["update.yaml"])
            self.assertTrue(upd["auto_reboot"])
            prov = yaml.safe_load(files["provider.yaml"])
            self.assertEqual(
                prov["config"]["server_url"], "https://updates.example.test/os"
            )
            self.assertIn("FAKEUPDATECA", prov["config"]["update_ca"])
            inst = yaml.safe_load(files["install.yaml"])
            self.assertNotIn("security", inst)
            self.assertEqual(inst["target"]["bus"], "nvme")
            incus = yaml.safe_load(files["incus.yaml"])
            self.assertTrue(incus["apply_defaults"])
            certs = incus["preseed"]["certificates"]
            self.assertEqual(certs[0]["type"], "client")
            self.assertIn("FAKECERT", certs[0]["certificate"])
            self.assertNotIn("PRIVATE KEY", files["incus.yaml"])

    def test_real_seed_refuses_placeholder(self):
        (make_seed.SECRETS / "wifi-password").write_text("placeholder-password\n")
        out = self.td / "real.tar"
        rc = self.render("real", out, allow=False)
        self.assertNotEqual(rc, 0)
        self.assertFalse(out.exists())

    def test_base_seed(self):
        out = self.td / "base.tar"
        self.assertEqual(self.render("base", out, allow=False), 0)
        files = self.read_tar(out)
        self.assertEqual(
            set(files),
            {"install.yaml", "applications.yaml", "incus.yaml", "update.yaml"},
        )
        self.assertNotIn("wifi.yaml", files)
        self.assertNotIn("network.yaml", files)


class BootstrapCertPathTests(unittest.TestCase):
    def test_monitoring_and_management_use_shared_host_cert_path(self):
        monitoring = (ROOT / "ansible/roles/monitoring/tasks/main.yml").read_text()
        self.assertIn(
            "incus_server_cert_path | default('/root/.config/incus/servercerts/' ~ site_hostname ~ '.crt')",
            monitoring,
        )
        management = (ROOT / "ansible/roles/management/tasks/main.yml").read_text()
        self.assertIn(
            'dest: "/root/.config/incus/servercerts/{{ site_hostname }}.crt"',
            management,
        )
        self.assertNotIn("servercerts/atlas.crt", management)
        bootstrap = (ROOT / "scripts/bootstrap.sh").read_text()
        self.assertIn(
            '-e "incus_server_cert_path=$CONF/servercerts/atlas.crt"', bootstrap
        )


if __name__ == "__main__":
    unittest.main()
