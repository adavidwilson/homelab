"""Tests for the developer tooling (scripts/dev)."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "dev"))

import builder
import capabilities
import dispatch
import fatseed
import host_setup
import secrets_check
import task_defs
from host import Host


class FatSeedTests(unittest.TestCase):
    def test_build_seed_contains_cloud_init_files(self):
        image = fatseed.build_cloud_init_seed(
            "#cloud-config\nhostname: builder\n", "instance-id: test-1\n"
        )
        self.assertEqual(len(image), fatseed.SECTORS * fatseed.SECTOR)
        self.assertEqual(image[510:512], b"\x55\xaa")
        self.assertIn(b"CIDATA", image[43:54])
        self.assertIn(b"FAT12", image[54:62])

        mcopy = shutil.which("mcopy") or str(Path.home() / ".local/tools/usr/bin/mcopy")
        mdir = shutil.which("mdir") or str(Path.home() / ".local/tools/usr/bin/mdir")
        if not (Path(mcopy).exists() and Path(mdir).exists()):
            self.skipTest("mtools not available to verify the FAT12 image")
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "seed.img"
            img.write_bytes(image)
            listing = subprocess.run(
                [mdir, "-i", str(img), "::/"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            self.assertIn("CIDATA", listing)
            self.assertIn("user-data", listing)
            self.assertIn("meta-data", listing)
            user_data = subprocess.run(
                [mcopy, "-i", str(img), "::/user-data", "-"],
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(user_data, b"#cloud-config\nhostname: builder\n")
            meta = subprocess.run(
                [mcopy, "-i", str(img), "::/meta-data", "-"],
                capture_output=True,
                check=True,
            ).stdout
            self.assertEqual(meta, b"instance-id: test-1\n")


class SecretsCheckTests(unittest.TestCase):
    def _make_valid_repo(self, root: Path) -> None:
        (root / ".gitignore").write_text("secrets/\nkeys/\nout/\nsite.env\n")
        secrets = root / "secrets"
        secrets.mkdir(mode=0o700)
        os.chmod(secrets, 0o700)
        values = {
            "wifi-ssid": "TestNetwork",
            "wifi-password": "a-real-passphrase-1234",
            "tailscale-authkey": "tskey-auth-kTESTKEY-abcdef123456",
            "desec-token": "token-abc-123",
        }
        for name, value in values.items():
            path = secrets / name
            path.write_text(value + "\n")
            os.chmod(path, 0o600)
        (root / "site.env").write_text(
            "SITE_HOSTNAME=atlas\n"
            "SITE_TIMEZONE=America/New_York\n"
            "LAB_DOMAIN=lab.adavidwilson.com\n"
            "UPDATE_SERVER_URL=http://10.10.0.3:8080/os\n"
            "UPDATE_CHANNEL=custom\n"
            "CADDY_ACME_MODE=staging\n"
            "CADDY_ACME_EMAIL=admin@adavidwilson.com\n"
            "ENABLE_HERMES=true\n"
        )
        keys = root / "keys"
        keys.mkdir(mode=0o700)
        os.chmod(keys, 0o700)
        (keys / "admin-client.key").write_text("-----BEGIN EC PRIVATE KEY-----\n")
        os.chmod(keys / "admin-client.key", 0o600)
        (keys / "admin-client.crt").write_text("-----BEGIN CERTIFICATE-----\n")
        (keys / "update-ca.crt").write_text("-----BEGIN CERTIFICATE-----\n")
        (keys / "mkosi.crt").write_text("-----BEGIN CERTIFICATE-----\n")
        incused = keys / "incusos"
        incused.mkdir(mode=0o700)
        os.chmod(incused, 0o700)

    def test_valid_fixture_passes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_valid_repo(root)
            results = secrets_check.Checker(root).run()
            failures = [r for r in results if not r.ok and not r.optional]
            self.assertEqual(failures, [])

    def test_missing_and_placeholder_are_actionable_and_never_leak(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".gitignore").write_text("secrets/\nkeys/\nout/\nsite.env\n")
            secrets = root / "secrets"
            secrets.mkdir(mode=0o700)
            os.chmod(secrets, 0o700)
            secret_value = "super-secret-value-987654321"
            (secrets / "wifi-ssid").write_text("placeholder\n")
            (secrets / "wifi-password").write_text(secret_value + "\n")
            os.chmod(secrets / "wifi-password", 0o644)
            results = secrets_check.Checker(root).run()
            names = {r.name: r for r in results}
            self.assertFalse(names["secrets/wifi-ssid value"].ok)
            self.assertIn("placeholder", names["secrets/wifi-ssid value"].detail)
            self.assertFalse(names["secrets/wifi-password permissions"].ok)
            self.assertIn(
                "chmod 600 secrets/wifi-password",
                names["secrets/wifi-password permissions"].fix,
            )
            self.assertFalse(names["site.env"].ok)
            self.assertFalse(names["keys/admin-client.{key,crt}"].ok)
            output = json.dumps([r.__dict__ for r in results])
            self.assertNotIn(secret_value, output)

    def test_cli_output_never_prints_secret_values(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_valid_repo(root)
            secret = "top-secret-value-xyz"
            (root / "secrets" / "wifi-password").write_text(secret + "\n")
            with mock.patch.object(secrets_check, "repo_root", return_value=root):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = secrets_check.main([])
            self.assertEqual(rc, 0)
            self.assertNotIn(secret, buf.getvalue())


class BuilderUnitTests(unittest.TestCase):
    def test_cloud_init_user_data_is_yaml_with_authorized_keys(self):
        data = builder._cloud_init_user_data(
            ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA test@example"]
        )
        try:
            import yaml

            parsed = yaml.safe_load(data)
        except ImportError:  # pragma: no cover
            self.skipTest("PyYAML not installed")
        self.assertEqual(parsed["hostname"], "homelab-builder")
        user = parsed["users"][0]
        self.assertEqual(user["name"], "builder")
        self.assertIn("NOPASSWD:ALL", user["sudo"])
        self.assertEqual(
            user["ssh_authorized_keys"],
            ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA test@example"],
        )
        self.assertFalse(parsed["ssh_pwauth"])

    def test_remote_create_script_has_rootless_qemu_contract(self):
        paths = builder.remote_paths("/home/david")
        script = builder._remote_create_script(
            paths,
            image_url="https://example.invalid/image.qcow2",
            image_sha512="a" * 128,
            image_version="20261217-2695",
            cpus=8,
            memory_gb=24,
            disk_gb=200,
            requested_port=0,
        )
        self.assertIn("hostfwd=tcp:127.0.0.1:$PORT-:22", script)
        self.assertIn("hostfwd", script)
        self.assertNotIn("0.0.0.0", script)
        self.assertIn("virtio-balloon-pci,free-page-reporting=on", script)
        self.assertIn("-machine q35,accel=kvm", script)
        self.assertIn("-smp 8", script)
        self.assertIn("-m 24G", script)
        self.assertIn('qemu-img resize "$DISK" 200G', script)
        self.assertIn("sha512sum -c -", script)
        self.assertIn("-daemonize", script)
        self.assertNotIn("sudo", script)

    def test_parse_connection(self):
        conn = builder._parse_connection("PORT=2300\nPID=123\nDISK=/x\nSEED=/y\n")
        self.assertEqual(conn["PORT"], "2300")
        self.assertEqual(conn["PID"], "123")

    def test_state_roundtrip_permissions(self):
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.dict(os.environ, {"HOMELAB_STATE_DIR": td}),
        ):
            state = {
                "version": 1,
                "host": "local",
                "guest_port": 2222,
                "key_path": "/k",
            }
            builder.save_state(state)
            self.assertEqual(builder.load_state(), state)
            state_path = Path(td) / "builder" / "state.json"
            self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(state_path.parent.stat().st_mode), 0o700)
            builder.clear_local_state()
            self.assertIsNone(builder.load_state())

    def test_guest_ssh_argv_proxyjump_only_for_remote(self):
        state = {
            "host": "david@desktop",
            "guest_port": 2300,
            "key_path": "/state/id_ed25519",
            "guest_user": "builder",
        }
        argv = builder.guest_ssh_argv(state, ["true"])
        self.assertIn("-J", argv)
        self.assertEqual(argv[argv.index("-J") + 1], "david@desktop")
        self.assertIn("-p", argv)
        self.assertEqual(argv[argv.index("-p") + 1], "2300")
        self.assertEqual(argv[-1], "true")
        local = dict(state, host="local")
        self.assertNotIn("-J", builder.guest_ssh_argv(local, ["true"]))

    def test_guest_ssh_argv_quotes_remote_command(self):
        state = {
            "host": "desktop",
            "guest_port": 2322,
            "key_path": "/state/id_ed25519",
            "guest_user": "builder",
        }
        argv = builder.guest_ssh_argv(
            state, ["bash", "-lc", "mkdir -p /home/builder/homelab && tar -xf -"]
        )
        self.assertEqual(
            argv[-1], "bash -lc 'mkdir -p /home/builder/homelab && tar -xf -'"
        )

    def test_changed_durable_paths_detects_missing_and_modified(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "keys").mkdir()
            present = root / "keys" / "a.key"
            present.write_text("abc")
            st = present.stat()
            entries = [
                {"path": "keys/a.key", "size": 3, "mtime": float(int(st.st_mtime))},
                {"path": "keys/missing.key", "size": 1, "mtime": 1.0},
                {"path": "keys/a.key", "size": 99, "mtime": float(int(st.st_mtime))},
            ]
            changed = builder._changed_durable_paths(root, entries)
            self.assertEqual(len(changed), 2)
            self.assertTrue(
                all(e["path"] == "keys/missing.key" or e["size"] == 99 for e in changed)
            )

    def test_destroy_gate_logic_uses_durable_digest(self):
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.dict(os.environ, {"HOMELAB_STATE_DIR": td}),
        ):
            state = {
                "version": 1,
                "host": "local",
                "guest_port": 2300,
                "key_path": str(Path(td) / "builder" / "id_ed25519"),
                "guest_user": "builder",
                "remote_paths": builder.remote_paths(str(Path(td) / "home")),
                "ready": True,
                "last_sync": {"digest": "old", "files": 1, "bytes": 10, "at": "x"},
            }
            builder.save_state(state)
            args = mock.Mock(force=False)
            with mock.patch.object(builder, "Host") as host_cls:
                host = host_cls.return_value
                host.run_capture.return_value = "exists"
                with mock.patch.object(
                    builder,
                    "durable_digest",
                    return_value={"digest": "new", "files": 2, "bytes": 20},
                ):
                    rc = builder.destroy(args)
            self.assertEqual(rc, 1)
            self.assertTrue((Path(td) / "builder" / "state.json").exists())


class TaskDefsDispatchTests(unittest.TestCase):
    def test_task_tiers(self):
        for name in (
            "lint",
            "lint:shell",
            "format",
            "test",
            "secrets:check",
            "secrets:admin-cert",
            "env:shell",
            "setup",
            "upstream:update",
        ):
            self.assertEqual(task_defs.TASKS[name].tier, "light", name)
        for name in (
            "build:image",
            "build:test-image",
            "build:caddy",
            "build:caddy:clean",
            "dist:site",
            "publish:update",
            "test:e2e",
            "test:e2e:bootstrap",
            "test:e2e:tailnet",
            "test:e2e:dr",
        ):
            self.assertEqual(task_defs.TASKS[name].tier, "heavy", name)
        for name in (
            "bootstrap",
            "status",
            "logs",
            "snapshot",
            "rollback",
            "dr:target:add",
            "dr:target:test",
            "dr:target:list",
            "dr:kit:backup",
            "dr:rotate",
            "dr:prune",
            "dr:list",
            "dr:restore",
            "update:stage",
            "update:apply",
            "update:verify",
            "update:rollout",
            "network:apply",
        ):
            self.assertEqual(task_defs.TASKS[name].tier, "operator", name)

    def test_build_image_command_accepts_version_or_flags(self):
        self.assertEqual(
            task_defs.command_for("build:image", []), "bash scripts/build.sh"
        )
        self.assertEqual(
            task_defs.command_for("build:image", ["202612241200"]),
            "bash scripts/build.sh --version 202612241200",
        )
        self.assertEqual(
            task_defs.command_for("build:image", ["--skip-apps"]),
            "bash scripts/build.sh --skip-apps",
        )
        self.assertEqual(
            task_defs.command_for("build:test-image", ["202612241200"]),
            "bash scripts/build.sh --test --version 202612241200",
        )

    def test_dist_site_discovers_version_when_omitted(self):
        cmd = task_defs.command_for("dist:site", [])
        self.assertIn("out/images/incusos-wifi-*.img", cmd)
        self.assertIn("--separate-seed", cmd)
        cmd2 = task_defs.command_for("dist:site", ["202612241200"])
        self.assertIn("version=202612241200", cmd2)
        cmd3 = task_defs.command_for("dist:site", ["202612241200", "--single-usb"])
        self.assertNotIn("--separate-seed", cmd3)
        self.assertNotIn("--single-usb", cmd3)

    def test_task_defs_help_and_overview(self):
        help_text = task_defs.task_help("build:image")
        self.assertIn("Usage: ./bin/mise run build:image", help_text)
        self.assertIn("--skip-apps", help_text)
        self.assertIn("Tier: heavy", help_text)
        overview = task_defs.task_overview()
        for name in ("lint", "test:e2e", "bootstrap", "publish:update"):
            self.assertIn(name, overview)

    def test_dispatch_help_short_circuits_without_environment(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = dispatch.main(["build:image", "--help"])
        self.assertEqual(rc, 0)
        self.assertIn("Build production Wi-Fi IncusOS image", buf.getvalue())
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = dispatch.main(["--help"])
        self.assertEqual(rc2, 0)
        self.assertIn("usage: ./bin/mise run <task>", buf2.getvalue())

    def test_lint_command_covers_existing_scripts_and_frozen_tools(self):
        cmd = task_defs.command_for("lint", [])
        for needle in (
            "shellcheck",
            "shfmt",
            "ruff check",
            "yamllint",
            "ansible-lint",
            "tofu validate",
            "markdownlint-cli2",
            "scripts/*.sh",
            "env/toolchain/*.sh",
            "mgmt/README.md",
        ):
            self.assertIn(needle, cmd)

    def _choose(
        self, tier, *, state=None, podman=False, reachable=False, target="", local=False
    ):
        env = {"HOMELAB_TARGET": target} if target else {}
        with mock.patch.dict(os.environ, env, clear=False):
            if not target:
                os.environ.pop("HOMELAB_TARGET", None)
            with (
                mock.patch.object(dispatch, "load_state", return_value=state),
                mock.patch.object(dispatch, "podman_usable", return_value=podman),
                mock.patch.object(
                    dispatch, "builder_reachable", return_value=reachable
                ),
            ):
                return dispatch.choose_environment(tier, "task", local=local)

    def test_dispatch_prefers_builder_for_light_when_reachable(self):
        state = {"host": "desktop", "ready": True}
        env, selected = self._choose("light", state=state, podman=True, reachable=True)
        self.assertEqual(env, "builder")
        self.assertEqual(selected, state)

    def test_dispatch_falls_back_to_container(self):
        state = {"host": "desktop", "ready": True}
        env, _ = self._choose("light", state=state, podman=True, reachable=False)
        self.assertEqual(env, "container")

    def test_dispatch_fails_fast_without_environment(self):
        with self.assertRaises(dispatch.DispatchError) as ctx:
            self._choose("light", podman=False, reachable=False)
        message = str(ctx.exception)
        self.assertIn("builder:create", message)
        self.assertIn("Podman", message)

    def test_heavy_requires_builder(self):
        with self.assertRaises(dispatch.DispatchError) as ctx:
            self._choose("heavy", podman=True)
        self.assertIn("builder:create", str(ctx.exception))
        state = {"host": "desktop", "ready": True}
        env, _ = self._choose("heavy", state=state, reachable=True)
        self.assertEqual(env, "builder")

    def test_local_task_always_uses_container(self):
        self.assertTrue(task_defs.TASKS["upstream:update"].local)
        state = {"host": "desktop", "ready": True}
        env, _ = self._choose(
            "light", state=state, podman=True, reachable=True, local=True
        )
        self.assertEqual(env, "container")
        with self.assertRaises(dispatch.DispatchError):
            self._choose("light", podman=False, local=True)
        with self.assertRaises(dispatch.DispatchError):
            self._choose("light", podman=True, target="builder", local=True)

    def test_operator_stays_in_container_even_with_builder(self):
        state = {"host": "desktop", "ready": True}
        env, _ = self._choose("operator", state=state, podman=True, reachable=True)
        self.assertEqual(env, "container")
        with self.assertRaises(dispatch.DispatchError):
            self._choose("operator", state=state, podman=False, reachable=True)

    def test_target_override_validation(self):
        with self.assertRaises(dispatch.DispatchError):
            self._choose("light", podman=True, target="bogus")
        env, _ = self._choose("light", podman=True, target="container")
        self.assertEqual(env, "container")
        with self.assertRaises(dispatch.DispatchError):
            self._choose("heavy", podman=True, target="container")


class CapabilitiesTests(unittest.TestCase):
    def test_parse_kv(self):
        facts = capabilities.parse_kv("arch=x86_64\nnested=Y\nqemu_version=QEMU 10\n")
        self.assertEqual(facts["arch"], "x86_64")
        self.assertEqual(facts["nested"], "Y")

    def test_local_host_probe_script_runs(self):
        out = Host("local").run_capture(capabilities.HOST_PROBE_SCRIPT, timeout=30)
        facts = capabilities.parse_kv(out)
        self.assertEqual(facts["uname_s"], "Linux")
        self.assertIn("arch", facts)
        self.assertIn("kvm_exists", facts)
        self.assertIn("nested", facts)
        self.assertIn("cpus", facts)

    def test_remediation_mentions_package_manager(self):
        apt = capabilities.packages_for("apt")
        self.assertIn("qemu-system-x86", apt["qemu"])
        self.assertIn("qemu-full", capabilities.packages_for("pacman")["qemu"])
        self.assertIn("pacman", capabilities.install_command("pacman", ["qemu-full"]))
        self.assertIn("nested=1", capabilities.nested_fix_command("vmx"))
        self.assertIn("kvm_amd", capabilities.nested_fix_command("svm"))


class HostSetupTests(unittest.TestCase):
    def test_parse_ports_and_default_key_path(self):
        self.assertEqual(host_setup.parse_ports("2322, 2323 2322"), (2322, 2323))
        with self.assertRaises(host_setup.HostSetupError):
            host_setup.parse_ports("")
        with self.assertRaises(host_setup.HostSetupError):
            host_setup.parse_ports("99999")
        path = host_setup.default_key_path("desktop")
        self.assertEqual(path.name, "desktop_ed25519")
        self.assertEqual(
            host_setup.default_key_path("local").name, "homelab-builder_ed25519"
        )

    def test_render_setup_script_is_key_only_and_restricts_sshd(self):
        pubkey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA test@example"
        script = host_setup.render_setup_script(
            "homelab-builder", pubkey, (2322, 2323), "desktop"
        )
        self.assertIn(pubkey, script)
        self.assertIn("Match User $USER_NAME", script)
        self.assertIn("PermitOpen $PERMIT_OPEN", script)
        self.assertIn("127.0.0.1:2322 127.0.0.1:2323", script)
        self.assertIn("usermod --groups kvm", script)
        self.assertIn("KEY_BLOB", script)
        self.assertIn("sshd -t", script)
        self.assertIn("authorized_keys", script)
        self.assertNotIn("BEGIN OPENSSH PRIVATE KEY", script)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "setup.sh"
            path.write_text(script)
            subprocess.run(["bash", "-n", str(path)], check=True)

    def test_evaluate_audit_passes_and_catches_violations(self):
        good = {
            "login_user": "homelab-builder",
            "primary_group": "homelab-builder",
            "groups": "homelab-builder kvm",
            "kvm_exists": "yes",
            "kvm_rw": "yes",
            "qemu-system-x86_64": "yes",
            "qemu-img": "yes",
            "nested": "1",
            "sshd_match": "yes",
            "sshd_restricted": "yes",
            "sudo_nopasswd": "no",
        }
        report = host_setup.evaluate_audit(good, "homelab-builder")
        self.assertTrue(report.ok)

        bad = dict(good, groups="homelab-builder kvm docker wheel", sudo_nopasswd="yes")
        report_bad = host_setup.evaluate_audit(bad, "homelab-builder")
        failed = {c.name for c in report_bad.failed}
        self.assertIn("least-privilege groups", failed)
        self.assertIn("no passwordless sudo", failed)

        missing_kvm = dict(good, kvm_rw="no", nested="missing", sshd_restricted="no")
        failed2 = {
            c.name
            for c in host_setup.evaluate_audit(missing_kvm, "homelab-builder").failed
        }
        self.assertIn("KVM /dev/kvm writable", failed2)
        self.assertIn("nested virtualization", failed2)
        self.assertIn("sshd Match restrictions", failed2)

    def test_update_ssh_config_block_preserves_extra_options(self):
        old = (
            "Host desktop\n"
            "  HostName 192.168.1.156\n"
            "  User david\n"
            "  ProxyJump bastion\n"
            "  IdentityFile ~/.ssh/id_ed25519\n"
            "\n"
            "Host mgmt\n"
            "  HostName 10.10.0.2\n"
        )
        block = host_setup.render_ssh_config_block(
            "desktop",
            "192.168.1.156",
            22,
            "homelab-builder",
            Path.home() / ".ssh" / "desktop_ed25519",
        )
        new_text, changed = host_setup.update_ssh_config_block(old, "desktop", block)
        self.assertTrue(changed)
        self.assertIn("User homelab-builder", new_text)
        self.assertIn("ProxyJump bastion", new_text)
        self.assertIn("IdentityFile ~/.ssh/desktop_ed25519", new_text)
        self.assertIn("Host mgmt", new_text)
        unchanged, changed2 = host_setup.update_ssh_config_block(
            new_text, "desktop", block
        )
        self.assertFalse(changed2)
        self.assertEqual(unchanged, new_text)


class RepoIntegrationTests(unittest.TestCase):
    def test_mise_wrapper_and_config_present(self):
        wrapper = ROOT / "bin" / "mise"
        self.assertTrue(wrapper.is_file())
        self.assertTrue(os.access(wrapper, os.X_OK))
        self.assertIn("2026.12.16", wrapper.read_text())
        config = (ROOT / "mise.toml").read_text()
        for task in (
            "[tasks.doctor]",
            "[tasks.lint]",
            '[tasks."builder:create"]',
            '[tasks."secrets:check"]',
            '[tasks."env:build"]',
            '[tasks."publish:update"]',
            '[tasks."upstream:update"]',
            '[tasks."builder:host:setup"]',
        ):
            self.assertIn(task, config)
        self.assertIn("raw_args = true", config)
        self.assertFalse((ROOT / "Makefile").exists())

    def test_toolchain_pin_files_exist(self):
        tc = ROOT / "env" / "toolchain"
        for name in (
            "versions.env",
            "provision-debian.sh",
            "requirements.lock",
            "package-lock.json",
            "ansible-collections.yml",
            "apt-packages.common.txt",
            "apt-packages.light.txt",
            "apt-packages.builder.txt",
        ):
            self.assertTrue((tc / name).is_file(), name)
        self.assertTrue((ROOT / "env" / "dev" / "Containerfile").is_file())


if __name__ == "__main__":
    unittest.main()
