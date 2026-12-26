#!/usr/bin/env python3
"""Unit tests for operator DR tooling and restore orchestration."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT / "mgmt" / "files"))
sys.path.append(str(ROOT / "scripts"))
import dr_restore
import restic_target as RT


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DR = load_module("atlas_dr", ROOT / "scripts" / "dr.py")


class TargetConfigTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self._saved = {}
        for name, value in {
            "ROOT": self.root,
            "KEYS": self.root / "keys",
            "SECRETS": self.root / "secrets",
            "BACKUP_SECRETS": self.root / "secrets" / "backup",
        }.items():
            self._saved[name] = getattr(DR, name)
            setattr(DR, name, value)
        (self.root / "keys").mkdir()
        (self.root / "secrets" / "backup").mkdir(parents=True)
        (self.root / "site.env").write_text("SITE_HOSTNAME=atlas\n")
        (self.root / "keys" / "admin-client.crt").write_text("cert")
        (self.root / "keys" / "admin-client.key").write_text("key")
        (self.root / "secrets" / "desec-token").write_text("token")

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(DR, name, value)
        self.td.cleanup()

    def _add_args(self, **overrides):
        base = {
            "name": "odroid",
            "kind": "sftp",
            "role": "primary",
            "host": None,
            "port": 8443,
            "mgmt": "mgmt",
            "target_host": "192.0.2.50",
            "target_user": "backup",
            "target_port": 22,
            "mgmt_target_host": None,
            "mgmt_target_port": None,
            "ssh_secret_name": None,
            "path": "/srv/atlas-backups",
            "ssh_key_file": None,
            "known_hosts_file": None,
            "endpoint": None,
            "bucket": None,
            "prefix": "atlas",
            "region": "us-east-1",
            "access_key_file": None,
            "secret_key_file": None,
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_sftp_target_add_writes_config_password_and_instructions(self):
        def fake_key(name, source=None):
            key = DR.BACKUP_SECRETS / f"{name}.key"
            pub = DR.BACKUP_SECRETS / f"{name}.key.pub"
            key.write_text("KEY\n")
            os.chmod(key, 0o600)
            pub.write_text(
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest atlas-backup-odroid\n"
            )
            return key, pub

        def fake_known(host, port, dest):
            Path(dest).write_text(f"host ssh-ed25519 AAAA{port}\n")

        buf = io.StringIO()
        with (
            mock.patch.object(DR, "_ensure_ssh_key", side_effect=fake_key),
            mock.patch.object(DR, "_fetch_known_hosts", side_effect=fake_known),
            contextlib.redirect_stdout(buf),
        ):
            rc = DR.cmd_target_add(self._add_args())
        self.assertEqual(rc, 0)
        output = buf.getvalue()
        self.assertIn("Target setup block for odroid", output)
        self.assertIn("sudo adduser", output)
        self.assertIn("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest", output)
        cfg_path = DR.BACKUP_SECRETS / "odroid.json"
        cfg = json.loads(cfg_path.read_text())
        self.assertEqual(cfg["kind"], "sftp")
        self.assertEqual(cfg["role"], "primary")
        self.assertEqual(cfg["repo"], "sftp:backup@192.0.2.50:/srv/atlas-backups")
        self.assertEqual(cfg["ssh_port"], 22)
        self.assertEqual(cfg["password_file"], "secrets/backup/odroid.pass")
        self.assertEqual(cfg_path.stat().st_mode & 0o777, 0o600)
        pass_path = DR.BACKUP_SECRETS / "odroid.pass"
        self.assertEqual(pass_path.stat().st_mode & 0o777, 0o600)
        self.assertGreater(len(pass_path.read_text().strip()), 20)

    def test_s3_target_add_copies_credentials_and_builds_repo_url(self):
        access = self.root / "access"
        access.write_text("ACCESS\n")
        secret = self.root / "secret"
        secret.write_text("SECRET\n")
        args = self._add_args(
            name="offsite",
            kind="s3",
            role="mirror",
            endpoint="s3.us-west-004.backblazeb2.com",
            bucket="atlas-bucket",
            prefix="atlas",
            region="us-west-004",
            access_key_file=str(access),
            secret_key_file=str(secret),
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = DR.cmd_target_add(args)
        self.assertEqual(rc, 0)
        cfg = json.loads((DR.BACKUP_SECRETS / "offsite.json").read_text())
        self.assertEqual(
            cfg["repo"], "s3:https://s3.us-west-004.backblazeb2.com/atlas-bucket/atlas"
        )
        self.assertEqual(cfg["aws_region"], "us-west-004")
        self.assertEqual((DR.BACKUP_SECRETS / "offsite.access").read_text(), "ACCESS\n")
        self.assertEqual((DR.BACKUP_SECRETS / "offsite.secret").read_text(), "SECRET\n")
        self.assertEqual(
            (DR.BACKUP_SECRETS / "offsite.access").stat().st_mode & 0o777, 0o600
        )

    def test_runtime_target_cfg_maps_secret_paths(self):
        pass_file = DR.BACKUP_SECRETS / "odroid.pass"
        pass_file.write_text("p")
        key = DR.BACKUP_SECRETS / "odroid.key"
        key.write_text("k")
        known = DR.BACKUP_SECRETS / "odroid.known_hosts"
        known.write_text("h")
        cfg = {
            "format": RT.FORMAT,
            "name": "odroid",
            "kind": "sftp",
            "role": "primary",
            "repo": "sftp:backup@host:/srv/backups",
            "password_file": str(pass_file),
            "ssh_key_file": str(key),
            "known_hosts_file": str(known),
            "ssh_host": "host",
            "ssh_user": "backup",
            "ssh_port": 22,
            "ssh_path": "/srv/backups",
        }
        runtime, pushes = DR._runtime_target_cfg("odroid", cfg)
        self.assertEqual(
            runtime["password_file"], "/etc/homelab/backup/secrets/odroid.pass"
        )
        self.assertEqual(
            runtime["ssh_key_file"], "/etc/homelab/backup/secrets/odroid.key"
        )
        self.assertEqual(
            runtime["known_hosts_file"],
            "/etc/homelab/backup/secrets/odroid.known_hosts",
        )
        self.assertEqual(len(pushes), 3)
        cfg["mgmt_ssh_host"] = "10.0.2.100"
        cfg["mgmt_ssh_port"] = 2222
        runtime, _ = DR._runtime_target_cfg("odroid", cfg)
        self.assertEqual(runtime["ssh_host"], "10.0.2.100")
        self.assertEqual(runtime["ssh_port"], 2222)
        self.assertEqual(runtime["repo"], "sftp:backup@10.0.2.100:/srv/backups")
        cfg["ssh_secret_name"] = "primary"
        shared, _ = DR._runtime_target_cfg("odroid", cfg)
        self.assertEqual(
            shared["ssh_key_file"], "/etc/homelab/backup/secrets/primary.key"
        )
        self.assertEqual(
            shared["known_hosts_file"],
            "/etc/homelab/backup/secrets/primary.known_hosts",
        )

    def test_deploy_target_pushes_config_and_secrets(self):
        pass_file = DR.BACKUP_SECRETS / "odroid.pass"
        pass_file.write_text("p")
        cfg = {
            "format": RT.FORMAT,
            "name": "odroid",
            "kind": "local",
            "role": "primary",
            "repo": str(self.root / "repo"),
            "password_file": str(pass_file),
        }
        calls = []

        def fake_incus(args, timeout=600, check=True):
            calls.append([str(a) for a in args])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(DR, "incus", side_effect=fake_incus):
            DR.deploy_target(None, "mgmt", "odroid", cfg)
        joined = [" ".join(c) for c in calls]
        self.assertTrue(any("install -d -m 0700" in c for c in joined))
        self.assertTrue(any("file push" in c and "odroid.pass" in c for c in joined))
        self.assertTrue(any("targets/odroid.json" in c for c in joined))

    def test_target_test_with_host_deploys_and_runs_remote_test(self):
        DR.BACKUP_SECRETS.mkdir(parents=True, exist_ok=True)
        (DR.BACKUP_SECRETS / "odroid.pass").write_text("p")
        RT.save_target(
            DR.BACKUP_SECRETS / "odroid.json",
            {
                "format": RT.FORMAT,
                "name": "odroid",
                "kind": "local",
                "role": "primary",
                "repo": str(self.root / "repo"),
                "password_file": "secrets/backup/odroid.pass",
            },
        )
        ctx = DR.SimpleContext(
            conf=Path("/tmp/conf"), host_cert=Path("/tmp/cert"), host="h", port=8443
        )

        @contextlib.contextmanager
        def fake_ctx(host, port):
            yield ctx

        buf = io.StringIO()
        with (
            mock.patch.object(DR, "host_context", side_effect=fake_ctx),
            mock.patch.object(DR, "deploy_target") as deploy_mock,
            mock.patch.object(
                DR,
                "remote_target_test",
                return_value={"status": "ok", "name": "odroid"},
            ),
            contextlib.redirect_stdout(buf),
        ):
            rc = DR.cmd_target_test(
                SimpleNamespace(name="odroid", host="h", port=8443, mgmt="mgmt")
            )
        self.assertEqual(rc, 0)
        deploy_mock.assert_called_once()
        self.assertIn('"status": "ok"', buf.getvalue())

    def test_kit_backup_snapshots_keys_secrets_and_site_env(self):
        RT.save_target(
            DR.BACKUP_SECRETS / "odroid.json",
            {
                "format": RT.FORMAT,
                "name": "odroid",
                "kind": "local",
                "role": "primary",
                "repo": str(self.root / "repo"),
                "password_file": "secrets/backup/odroid.pass",
            },
        )
        (DR.BACKUP_SECRETS / "odroid.pass").write_text("p")
        fake = SimpleNamespace(
            returncode=0,
            stdout=b'{"message_type":"summary","snapshot_id":"abc"}\n',
            stderr=b"",
        )
        with mock.patch.object(RT, "run_restic", return_value=fake) as run_mock:
            rc = DR.cmd_kit_backup(SimpleNamespace(name="primary", timeout=60))
        self.assertEqual(rc, 0)
        args = run_mock.call_args.args[1]
        self.assertEqual(args[:4], ["--no-cache", "backup", "--tag", "atlas-kit"])
        self.assertIn(str(self.root / "keys"), args)
        self.assertIn(str(self.root / "secrets"), args)
        self.assertIn(str(self.root / "site.env"), args)

    def test_rotate_initializes_and_copies_to_local_repo(self):
        source_repo = self.root / "src-repo"
        source_repo.mkdir()
        pass_file = DR.BACKUP_SECRETS / "odroid.pass"
        pass_file.write_text("p")
        RT.save_target(
            DR.BACKUP_SECRETS / "odroid.json",
            {
                "format": RT.FORMAT,
                "name": "odroid",
                "kind": "local",
                "role": "primary",
                "repo": str(source_repo),
                "password_file": "secrets/backup/odroid.pass",
            },
        )
        drive = self.root / "drive"
        drive.mkdir()
        buf = io.StringIO()
        with (
            mock.patch.object(RT, "repo_initialized", return_value=(False, "")),
            mock.patch.object(RT, "init_repo") as init_mock,
            mock.patch.object(RT, "copy_snapshots") as copy_mock,
            mock.patch.object(RT, "snapshots", return_value=[{"id": "1"}]),
            contextlib.redirect_stdout(buf),
        ):
            rc = DR.cmd_rotate(SimpleNamespace(path=str(drive), source="primary"))
        self.assertEqual(rc, 0)
        init_mock.assert_called_once()
        self.assertEqual(init_mock.call_args.kwargs["source_cfg"]["name"], "odroid")
        copy_mock.assert_called_once()
        self.assertEqual(json.loads(buf.getvalue())["snapshots"], 1)


class RestoreToolingTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.pass_file = self.root / "pass"
        self.pass_file.write_text("secret\n")
        self.cfg = {
            "format": RT.FORMAT,
            "name": "local",
            "kind": "local",
            "role": "primary",
            "repo": str(self.root / "repo"),
            "password_file": str(self.pass_file),
        }
        (self.root / "repo").mkdir()

    def tearDown(self):
        self.td.cleanup()

    def _tar_bytes(self, files):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def test_snapshot_index_and_latest_complete_run(self):
        snaps = [
            {
                "id": "p2",
                "short_id": "p2",
                "time": "2026-01-02T00:00:00Z",
                "tags": ["atlas-dr", "platform", "run:20260102T000000Z"],
            },
            {
                "id": "g2",
                "short_id": "g2",
                "time": "2026-01-02T00:00:00Z",
                "tags": ["atlas-dr", "guest:dns", "run:20260102T000000Z"],
            },
            {
                "id": "p1",
                "short_id": "p1",
                "time": "2026-01-01T000000Z",
                "tags": ["atlas-dr", "platform", "run:20260101T000000Z"],
            },
        ]
        with mock.patch.object(dr_restore.rt, "snapshots", return_value=snaps):
            index = dr_restore.snapshot_index(self.cfg)
            self.assertIn("20260102T000000Z", index)
            run_id, entry = dr_restore.select_run(self.cfg, "latest")
        self.assertEqual(run_id, "20260102T000000Z")
        self.assertEqual(entry["platform"], "p2")
        self.assertEqual(entry["guests"], {"dns": "g2"})

    def test_full_restore_imports_in_dependency_order(self):
        manifest = {
            "format": dr_restore.FORMAT,
            "run_id": "20260102T000000Z",
            "site_hostname": "atlas",
            "repo_commit": "HEAD",
            "guests": {
                "mgmt": {"role": "management", "ipv4": "10.10.0.2"},
                "dns": {"role": "dns", "ipv4": "10.10.0.53"},
                "hermes": {"role": "hermes", "ipv4": "10.10.0.40"},
            },
            "volumes": {},
            "start_order": ["mgmt", "dns", "hermes"],
            "infra": {
                "network": {"name": "homelab0", "config": {}},
                "profile": {"name": "homelab", "config": {}, "devices": {}},
            },
        }
        entry = {
            "platform": "p",
            "guests": {"mgmt": "g1", "dns": "g2", "hermes": "g3"},
            "volumes": {},
        }
        platform_dir = self.root / "platform"
        platform_dir.mkdir()
        (platform_dir / "mgmt-client.crt").write_text("CERT\n")
        calls = []

        def fake_incus(args, timeout=600, check=True):
            calls.append([str(a) for a in args])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        stream_calls = []

        def fake_stream(cfg, sid, path, command, timeout=21600):
            stream_calls.append([str(a) for a in command])

        with (
            mock.patch.object(dr_restore, "select_run", return_value=("r1", entry)),
            mock.patch.object(dr_restore, "verify_repo"),
            mock.patch.object(
                dr_restore, "extract_platform", return_value=(manifest, platform_dir)
            ),
            mock.patch.object(dr_restore, "guest_states", return_value={}),
            mock.patch.object(dr_restore, "network_names", return_value={}),
            mock.patch.object(dr_restore, "profile_names", return_value={}),
            mock.patch.object(dr_restore, "trust_rows", return_value=[]),
            mock.patch.object(dr_restore, "guest_state", return_value="STOPPED"),
            mock.patch.object(
                dr_restore, "stream_restic_dump", side_effect=fake_stream
            ),
            mock.patch.object(dr_restore, "incus", side_effect=fake_incus),
            mock.patch.object(dr_restore, "wait_running"),
            mock.patch.object(dr_restore, "wait_agent"),
            mock.patch.object(dr_restore, "stop_mgmt_timers") as timers_mock,
            mock.patch.object(dr_restore, "fix_mgmt_cert") as cert_mock,
            mock.patch.object(dr_restore, "wait_hermes_ssh"),
            mock.patch.object(dr_restore, "finalize_restored_host") as finalize_mock,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            summary = dr_restore.restore_full(
                self.cfg, "/tmp/host.crt", workdir=str(self.root / "work")
            )
        self.assertTrue(summary["restored"])
        self.assertEqual(summary["guests"], ["dns", "hermes", "mgmt"])
        joined = [" ".join(c) for c in calls]
        self.assertTrue(any(c.startswith("network create homelab0") for c in joined))
        self.assertTrue(any(c.startswith("profile create homelab") for c in joined))
        imports = [c for c in stream_calls if c[:2] == ["incus", "import"]]
        self.assertEqual(len(imports), 3)
        starts = [c for c in joined if c.startswith("start ")]
        self.assertEqual(starts[0], "start mgmt")
        self.assertIn("start dns", starts)
        self.assertIn("start hermes", starts)
        timers_mock.assert_called_once_with("mgmt")
        cert_mock.assert_called_once()
        finalize_mock.assert_called_once()

    def test_full_restore_refuses_non_fresh_host_without_replace(self):
        entry = {"platform": "p", "guests": {"mgmt": "g1"}, "volumes": {}}
        manifest = {
            "format": dr_restore.FORMAT,
            "guests": {"mgmt": {"role": "management"}},
            "infra": {},
        }
        with (
            mock.patch.object(dr_restore, "select_run", return_value=("r1", entry)),
            mock.patch.object(dr_restore, "verify_repo"),
            mock.patch.object(
                dr_restore, "extract_platform", return_value=(manifest, self.root)
            ),
            mock.patch.object(
                dr_restore, "guest_states", return_value={"mgmt": "RUNNING"}
            ),
            self.assertRaises(dr_restore.RestoreError),
        ):
            dr_restore.restore_full(
                self.cfg, "/tmp/host.crt", workdir=str(self.root / "work")
            )

    def test_restore_file_extracts_container_path(self):
        tar_path = self.root / "guest-caddy.tar"
        tar_path.write_bytes(
            self._tar_bytes(
                {
                    "backup.yaml": b"config: {}\n",
                    "rootfs/etc/caddy/Caddyfile": b"site\n",
                    "rootfs/var/lib/caddy/other": b"x\n",
                }
            )
        )
        entry = {"platform": "p", "guests": {"caddy": "g1"}, "volumes": {}}

        def fake_dump(cfg, sid, path, out_path, timeout=21600):
            Path(out_path).write_bytes(tar_path.read_bytes())
            return Path(out_path)

        out = self.root / "out"
        with (
            mock.patch.object(dr_restore, "select_run", return_value=("r1", entry)),
            mock.patch.object(dr_restore, "restic_dump_to_file", side_effect=fake_dump),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            summary = dr_restore.restore_file(
                self.cfg, "caddy", "/etc/caddy/Caddyfile", out, run="r1"
            )
        self.assertEqual(summary["matched"], 1)
        self.assertEqual((out / "etc/caddy/Caddyfile").read_text(), "site\n")
        self.assertFalse((out / "var/lib/caddy/other").exists())

    def test_restore_file_extracts_real_incus_container_layout(self):
        tar_path = self.root / "guest-caddy.tar"
        tar_path.write_bytes(
            self._tar_bytes(
                {
                    "backup/index.yaml": b"name: caddy\n",
                    "backup/container/backup.yaml": b"config: {}\n",
                    "backup/container/metadata.yaml": b"type: container\n",
                    "backup/container/rootfs/etc/caddy/Caddyfile": b"site\n",
                    "backup/container/rootfs/etc/caddy/other": b"y\n",
                    "backup/container/rootfs/var/lib/caddy/other": b"x\n",
                }
            )
        )
        entry = {"platform": "p", "guests": {"caddy": "g1"}, "volumes": {}}

        def fake_dump(cfg, sid, path, out_path, timeout=21600):
            Path(out_path).write_bytes(tar_path.read_bytes())
            return Path(out_path)

        out = self.root / "out-real"
        with (
            mock.patch.object(dr_restore, "select_run", return_value=("r1", entry)),
            mock.patch.object(dr_restore, "restic_dump_to_file", side_effect=fake_dump),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            summary = dr_restore.restore_file(
                self.cfg, "caddy", "/etc/caddy", out, run="r1"
            )
        self.assertEqual(summary["matched"], 2)
        self.assertEqual((out / "etc/caddy/Caddyfile").read_text(), "site\n")
        self.assertEqual((out / "etc/caddy/other").read_text(), "y\n")
        self.assertFalse((out / "var/lib/caddy/other").exists())

    def test_restore_file_handles_nested_rootfs_tar(self):
        nested = self._tar_bytes({"etc/hostname": b"atlas\n"})
        outer = self._tar_bytes({"backup.yaml": b"x\n", "rootfs.tar": nested})
        entry = {"platform": "p", "guests": {"caddy": "g1"}, "volumes": {}}

        def fake_dump(cfg, sid, path, out_path, timeout=21600):
            Path(out_path).write_bytes(outer)
            return Path(out_path)

        out = self.root / "out2"
        with (
            mock.patch.object(dr_restore, "select_run", return_value=("r1", entry)),
            mock.patch.object(dr_restore, "restic_dump_to_file", side_effect=fake_dump),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            summary = dr_restore.restore_file(
                self.cfg, "caddy", "/etc/hostname", out, run="r1"
            )
        self.assertEqual(summary["matched"], 1)
        self.assertEqual((out / "etc/hostname").read_text(), "atlas\n")

    def test_stage_repo_tree_falls_back_to_working_tree_bundle_without_git(self):
        fake_root = self.root / "gitless-repo"
        (fake_root / "scripts").mkdir(parents=True)
        (fake_root / "config").mkdir()
        shutil.copy2(
            ROOT / "scripts" / "make_repo_bundle.py",
            fake_root / "scripts" / "make_repo_bundle.py",
        )
        (fake_root / "config" / "homelab.yaml").write_text("guests: {}\n")
        (fake_root / "README.md").write_text("# test\n")
        site = self.root / "site-stage"
        site.mkdir()
        dr_restore._stage_repo_tree(site, fake_root, "deadbeef")
        self.assertEqual((site / "config" / "homelab.yaml").read_text(), "guests: {}\n")
        self.assertTrue((site / "README.md").is_file())
        self.assertFalse((self.root / "repo-bundle.tar.gz").exists())

    def test_restore_file_dispatches_adhoc_rotated_repo(self):
        repo = self.root / "rotated"
        repo.mkdir()
        pass_file = self.root / "rot.pass"
        pass_file.write_text("secret\n")
        calls = []

        def fake_restore_file(cfg, guest, path, out, **kwargs):
            calls.append((cfg, guest, path, out, kwargs))
            return {"restored": True}

        args = SimpleNamespace(
            repo=str(repo),
            password_file=str(pass_file),
            from_name="primary",
            guest="test-app",
            file="/root/marker",
            out=str(self.root / "out"),
            run="latest",
            workdir=str(self.root / "work"),
            host=None,
            port=8443,
            replace=False,
            skip_verify=False,
            site_env=None,
        )
        (self.root / "out").mkdir()
        with (
            mock.patch.object(
                dr_restore, "restore_file", side_effect=fake_restore_file
            ),
        ):
            rc = DR.cmd_restore(args)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0]["kind"], "local")
        self.assertEqual(calls[0][0]["repo"], str(repo))
        self.assertEqual(calls[0][0]["password_file"], str(pass_file))

    def test_restore_file_rejects_traversal_and_vm_disk(self):
        with self.assertRaises(dr_restore.RestoreError):
            dr_restore._safe_relpath("../etc/passwd")
        outer = self._tar_bytes(
            {
                "backup/index.yaml": b"x\n",
                "backup/virtual-machine/root.img": b"disk",
            }
        )
        entry = {"platform": "p", "guests": {"hermes": "g1"}, "volumes": {}}

        def fake_dump(cfg, sid, path, out_path, timeout=21600):
            Path(out_path).write_bytes(outer)
            return Path(out_path)

        with (
            mock.patch.object(dr_restore, "select_run", return_value=("r1", entry)),
            mock.patch.object(dr_restore, "restic_dump_to_file", side_effect=fake_dump),
            self.assertRaises(dr_restore.RestoreError) as ctx,
        ):
            dr_restore.restore_file(
                self.cfg, "hermes", "/etc/hostname", self.root / "out3", run="r1"
            )
        self.assertIn("VM disk image", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
