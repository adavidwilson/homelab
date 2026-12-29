#!/usr/bin/env python3
"""Unit tests for restic target helpers and the mgmt backup orchestrator."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mgmt" / "files"))
import restic_target as RT


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BACKUP = load_module("homelab_backup", ROOT / "mgmt" / "files" / "homelab_backup.py")
ORIGINAL_PRUNE_REPO = BACKUP.prune_repo
BACKUP_ORIG_CUSTOM_VOLUMES = BACKUP.custom_volumes


def make_target_files(root):
    root = Path(root)
    pass_file = root / "pass"
    pass_file.write_text("secret\n")
    key = root / "key"
    key.write_text("key\n")
    known = root / "known_hosts"
    known.write_text("host ssh-ed25519 AAAA\n")
    return pass_file, key, known


class ResticTargetTests(unittest.TestCase):
    def test_load_save_roundtrip_resolves_relative_secret_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "secrets" / "backup").mkdir(parents=True)
            cfg = {
                "format": RT.FORMAT,
                "name": "odroid",
                "kind": "sftp",
                "role": "primary",
                "repo": "sftp:backup@host:/srv/backups",
                "password_file": "secrets/backup/odroid.pass",
                "ssh_key_file": "secrets/backup/odroid.key",
                "known_hosts_file": "secrets/backup/odroid.known_hosts",
                "ssh_host": "host",
                "ssh_user": "backup",
                "ssh_port": 2222,
            }
            path = root / "secrets" / "backup" / "odroid.json"
            RT.save_target(path, cfg)
            loaded = RT.load_target(path, base=root)
            self.assertTrue(loaded["password_file"].startswith(str(root)))
            self.assertTrue(loaded["ssh_key_file"].startswith(str(root)))
            self.assertTrue(loaded["known_hosts_file"].startswith(str(root)))
            self.assertEqual(loaded["ssh_port"], 2222)

    def test_validate_requires_secret_files_for_sftp(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = {
                "format": RT.FORMAT,
                "name": "x",
                "kind": "sftp",
                "role": "primary",
                "repo": "sftp:u@h:/p",
                "password_file": str(Path(td) / "missing"),
                "ssh_key_file": str(Path(td) / "missing2"),
                "known_hosts_file": str(Path(td) / "missing3"),
                "ssh_host": "h",
                "ssh_user": "u",
            }
            with self.assertRaises(RT.TargetError):
                RT.validate_target(cfg)

    def test_sftp_env_and_global_args(self):
        with tempfile.TemporaryDirectory() as td:
            pass_file, key, known = make_target_files(td)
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
                "ssh_port": 2222,
            }
            RT.validate_target(cfg)
            env = RT.target_env(cfg)
            self.assertEqual(env["RESTIC_REPOSITORY"], cfg["repo"])
            self.assertEqual(env["RESTIC_PASSWORD_FILE"], str(pass_file))
            args = RT.target_global_args(cfg)
            self.assertEqual(args[0], "-o")
            self.assertIn("sftp.args=", args[1])
            self.assertIn(f"-i {key}", args[1])
            self.assertIn("-p 2222", args[1])
            self.assertIn(f"UserKnownHostsFile={known}", args[1])

    def test_s3_env_reads_credentials(self):
        with tempfile.TemporaryDirectory() as td:
            pass_file = Path(td) / "pass"
            pass_file.write_text("p\n")
            access = Path(td) / "access"
            access.write_text("ACCESS\n")
            secret = Path(td) / "secret"
            secret.write_text("SECRET\n")
            cfg = {
                "format": RT.FORMAT,
                "name": "b2",
                "kind": "s3",
                "role": "mirror",
                "repo": "s3:https://s3.example/bucket/atlas",
                "password_file": str(pass_file),
                "aws_access_key_file": str(access),
                "aws_secret_key_file": str(secret),
                "aws_region": "us-west-004",
            }
            RT.validate_target(cfg)
            env = RT.target_env(cfg)
            self.assertEqual(env["AWS_ACCESS_KEY_ID"], "ACCESS")
            self.assertEqual(env["AWS_SECRET_ACCESS_KEY"], "SECRET")
            self.assertEqual(env["AWS_DEFAULT_REGION"], "us-west-004")

    def test_local_target_requires_absolute_repo_path(self):
        with tempfile.TemporaryDirectory() as td:
            pass_file, _, _ = make_target_files(td)
            cfg = {
                "format": RT.FORMAT,
                "name": "local",
                "kind": "local",
                "role": "primary",
                "repo": "relative/path",
                "password_file": str(pass_file),
            }
            with self.assertRaises(RT.TargetError):
                RT.validate_target(cfg)

    def test_copy_snapshots_builds_from_args_and_global_args(self):
        with tempfile.TemporaryDirectory() as td:
            pass_file, key, known = make_target_files(td)
            src = {
                "format": RT.FORMAT,
                "name": "src",
                "kind": "sftp",
                "role": "primary",
                "repo": "sftp:backup@host:/src",
                "password_file": str(pass_file),
                "ssh_key_file": str(key),
                "known_hosts_file": str(known),
                "ssh_host": "host",
                "ssh_user": "backup",
                "ssh_port": 22,
            }
            dest = {
                "format": RT.FORMAT,
                "name": "dest",
                "kind": "local",
                "role": "mirror",
                "repo": str(Path(td) / "repo"),
                "password_file": str(pass_file),
            }
            with mock.patch.object(
                RT,
                "run_restic",
                return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
            ) as run_mock:
                RT.copy_snapshots(src, dest)
            args = run_mock.call_args.args[1]
            self.assertEqual(
                args[:5],
                [
                    "copy",
                    "--from-repo",
                    src["repo"],
                    "--from-password-file",
                    str(pass_file),
                ],
            )
            self.assertNotIn("--host", args)
            kwargs = run_mock.call_args.kwargs
            self.assertEqual(kwargs["extra_global"][0], "-o")
            self.assertIn("sftp.args=", kwargs["extra_global"][1])

    def test_init_repo_copies_chunker_params_from_primary(self):
        with tempfile.TemporaryDirectory() as td:
            pass_file, _key, _known = make_target_files(td)
            src = {
                "format": RT.FORMAT,
                "name": "src",
                "kind": "local",
                "role": "primary",
                "repo": str(Path(td) / "src"),
                "password_file": str(pass_file),
            }
            dest = {
                "format": RT.FORMAT,
                "name": "dest",
                "kind": "local",
                "role": "mirror",
                "repo": str(Path(td) / "dest"),
                "password_file": str(pass_file),
            }
            with mock.patch.object(
                RT,
                "run_restic",
                return_value=SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
            ) as run_mock:
                RT.init_repo(dest, source_cfg=src)
            args = run_mock.call_args.args[1]
            self.assertEqual(args[0], "init")
            self.assertIn("--from-repo", args)
            self.assertIn("--copy-chunker-params", args)

    def test_run_restic_stream_emits_json_and_captures_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pass_file = root / "pass"
            pass_file.write_text("secret\n")
            cfg = {
                "format": RT.FORMAT,
                "name": "local",
                "kind": "local",
                "role": "primary",
                "repo": str(root / "repo"),
                "password_file": str(pass_file),
            }
            script = root / "restic"
            script.write_text(
                r"""#!/bin/sh
if [ "$1" = "fail" ]; then echo boom >&2; exit 3; fi
printf '%s\n' '{"message_type":"status","bytes_done":1048576}'
printf '%s\n' '{"message_type":"summary","snapshot_id":"abc"}'
printf 'warning\n' >&2
"""
            )
            script.chmod(0o755)
            env = {"PATH": f"{root}{os.pathsep}{os.environ.get('PATH', '')}"}
            seen = []
            result = RT.run_restic_stream(
                cfg,
                ["backup"],
                extra_env=env,
                on_json=seen.append,
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(
                [obj["message_type"] for obj in seen], ["status", "summary"]
            )
            self.assertIn(b'"snapshot_id":"abc"', result.stdout)
            self.assertEqual(result.stderr, b"warning\n")
            with self.assertRaises(RT.TargetError):
                RT.run_restic_stream(cfg, ["fail"], extra_env=env)

    def test_repo_initialized_handles_missing_repository(self):
        missing = SimpleNamespace(
            returncode=10, stdout=b"", stderr=b"repository does not exist"
        )
        with mock.patch.object(RT, "run_restic", return_value=missing):
            self.assertEqual(RT.repo_initialized({"name": "x"})[0], False)
        ok = SimpleNamespace(returncode=0, stdout=b"{}", stderr=b"")
        with mock.patch.object(RT, "run_restic", return_value=ok):
            self.assertEqual(RT.repo_initialized({"name": "x"})[0], True)
        bad = SimpleNamespace(returncode=1, stdout=b"", stderr=b"auth failed")
        with (
            mock.patch.object(RT, "run_restic", return_value=bad),
            self.assertRaises(RT.TargetError),
        ):
            RT.repo_initialized({"name": "x"})


class BackupOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.repo = self.root / "repo"
        self.state = self.root / "state"
        self.targets = self.root / "targets"
        self.secrets = self.root / "secrets"
        self.incus_conf = self.root / "incus"
        for path in (
            self.repo / "secrets",
            self.repo / "tofu",
            self.repo / "config",
            self.state,
            self.targets,
            self.secrets,
            self.incus_conf,
        ):
            path.mkdir(parents=True, exist_ok=True)
        (self.repo / "site.env").write_text(
            "SITE_HOSTNAME=atlas\nLAB_DOMAIN=lab.test\n"
        )
        (self.repo / "tofu" / "terraform.tfstate").write_text('{"version":4}\n')
        (self.repo / "tofu" / ".terraform.lock.hcl").write_text("# lock\n")
        (self.incus_conf / "client.crt").write_text("CERT\n")
        (self.incus_conf / "client.key").write_text("KEY\n")
        pass_file = self.root / "primary.pass"
        pass_file.write_text("secret\n")
        self.primary = {
            "format": RT.FORMAT,
            "name": "odroid",
            "kind": "local",
            "role": "primary",
            "repo": str(self.root / "primary-repo"),
            "password_file": str(pass_file),
        }
        mirror_pass = self.root / "mirror.pass"
        mirror_pass.write_text("secret2\n")
        self.mirror = {
            "format": RT.FORMAT,
            "name": "offsite",
            "kind": "local",
            "role": "mirror",
            "repo": str(self.root / "mirror-repo"),
            "password_file": str(mirror_pass),
        }
        RT.save_target(self.targets / "odroid.json", self.primary)
        self.saved = {}
        overrides = {
            "REPO": self.repo,
            "STATE": self.state,
            "STATUS": self.state / "backup-status.json",
            "LOG": self.state / "backup.log",
            "LOCK": self.state / "reconcile.lock",
            "SITE_ENV": self.repo / "site.env",
            "BACKUP_ENV": self.root / "missing.env",
            "TARGETS_DIR": self.targets,
            "CATALOG": self.repo / "config" / "homelab.yaml",
            "TOFU_DIR": self.repo / "tofu",
            "TOFU_STATE": self.repo / "tofu" / "terraform.tfstate",
            "TOFU_LOCK": self.repo / "tofu" / ".terraform.lock.hcl",
            "SECRETS": self.secrets,
            "INCUS_CONF_DIR": self.incus_conf,
        }
        for key, value in overrides.items():
            self.saved[key] = getattr(BACKUP, key)
            setattr(BACKUP, key, value)
        self.calls = []
        self.snapshot_counter = 0
        self.fail_filename = None

        def fake_backup(
            target, filename, command, *, run_id, host, extra_tag=None, timeout=21600
        ):
            if self.fail_filename == filename:
                raise BACKUP.BackupError(f"boom {filename}")
            self.calls.append(("backup", filename, list(command), extra_tag))
            self.snapshot_counter += 1
            return f"{self.snapshot_counter:064x}"

        patches = {
            "load_catalog": mock.Mock(
                return_value={
                    "guests": {
                        "mgmt": {"role": "management", "ipv4": "10.10.0.2"},
                        "dns": {"role": "dns", "ipv4": "10.10.0.53"},
                        "caddy": {"role": "caddy", "ipv4": "10.10.0.10"},
                        "hermes": {
                            "role": "hermes",
                            "ipv4": "10.10.0.40",
                            "type": "virtual-machine",
                        },
                    }
                }
            ),
            "incus_guests": mock.Mock(
                return_value={
                    "mgmt": "RUNNING",
                    "dns": "RUNNING",
                    "caddy": "RUNNING",
                    "hermes": "RUNNING",
                }
            ),
            "custom_volumes": mock.Mock(return_value=[]),
            "pause_timers": mock.Mock(return_value=["homelab-reconcile.timer"]),
            "restore_timers": mock.Mock(),
            "stop_guest": mock.Mock(
                side_effect=lambda name: self.calls.append(("stop", name))
            ),
            "start_guest": mock.Mock(
                side_effect=lambda name: self.calls.append(("start", name))
            ),
            "sync_guest": mock.Mock(),
            "restic_backup_command": mock.Mock(side_effect=fake_backup),
            "git_bundle_bytes": mock.Mock(return_value=b"bundle"),
            "collect_host_info": mock.Mock(return_value={"client_version": "7.8.0"}),
            "capture_infra": mock.Mock(
                return_value={
                    "network": {"name": "homelab0", "config": {}},
                    "profile": {"name": "homelab", "config": {}, "devices": {}},
                }
            ),
            "repo_commit_info": mock.Mock(
                return_value={"head": "a" * 40, "applied": "a" * 40, "dirty": False}
            ),
            "copy_to_mirrors": mock.Mock(return_value={"offsite": {"state": "copied"}}),
            "prune_repo": mock.Mock(return_value="ok"),
        }
        self.patchers = []
        for name, patcher in patches.items():
            p = mock.patch.object(BACKUP, name, patcher)
            p.start()
            self.patchers.append(p)

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        for key, value in self.saved.items():
            setattr(BACKUP, key, value)
        self.td.cleanup()

    def test_create_backup_stops_guests_streams_and_copies(self):
        RT.save_target(self.targets / "offsite.json", self.mirror)
        rc = BACKUP.create_backup()
        self.assertEqual(rc, 0)
        status = json.loads((self.state / "backup-status.json").read_text())
        self.assertEqual(status["state"], "success")
        self.assertEqual(sorted(status["guests"]), ["caddy", "dns", "hermes", "mgmt"])
        self.assertEqual(status["mirrors"], {"offsite": {"state": "copied"}})
        backup_calls = [c for c in self.calls if c[0] == "backup"]
        filenames = [c[1] for c in backup_calls]
        self.assertEqual(
            filenames,
            [
                "guests/dns.tar",
                "guests/caddy.tar",
                "guests/hermes.tar",
                "guests/mgmt.tar",
                "platform.tar",
            ],
        )
        self.assertEqual(
            backup_calls[-2][2],
            ["incus", "export", "mgmt", "-", "--instance-only", "--compression=none"],
        )
        self.assertEqual(
            backup_calls[0][2],
            ["incus", "export", "dns", "-", "--instance-only", "--compression=none"],
        )
        self.assertEqual(
            self.calls[:6],
            [
                ("stop", "dns"),
                ("backup", "guests/dns.tar", backup_calls[0][2], "guest:dns"),
                ("start", "dns"),
                ("stop", "caddy"),
                ("backup", "guests/caddy.tar", backup_calls[1][2], "guest:caddy"),
                ("start", "caddy"),
            ],
        )
        self.assertNotIn(("stop", "mgmt"), self.calls)
        BACKUP.restore_timers.assert_called_once_with(["homelab-reconcile.timer"])
        BACKUP.prune_repo.assert_called_once()
        BACKUP.copy_to_mirrors.assert_called_once()
        self.assertEqual(list(self.state.glob("backup-meta-*")), [])

    def test_failed_export_restarts_guest_and_records_failure(self):
        self.fail_filename = "guests/caddy.tar"
        rc = BACKUP.create_backup()
        self.assertEqual(rc, 1)
        status = json.loads((self.state / "backup-status.json").read_text())
        self.assertEqual(status["state"], "failed")
        self.assertIn("boom", status["error"])
        self.assertIn(("start", "caddy"), self.calls)
        BACKUP.restore_timers.assert_called_once()
        self.assertEqual(list(self.state.glob("backup-meta-*")), [])

    def test_disabled_without_target(self):
        for path in self.targets.glob("*.json"):
            path.unlink()
        rc = BACKUP.create_backup()
        self.assertEqual(rc, 0)
        status = json.loads((self.state / "backup-status.json").read_text())
        self.assertEqual(status["state"], "disabled")
        BACKUP.restic_backup_command.assert_not_called()

    def test_prune_repo_builds_retention_arguments(self):
        fake = SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        with (
            mock.patch.object(BACKUP, "prune_repo", ORIGINAL_PRUNE_REPO),
            mock.patch.object(BACKUP.rt, "run_restic", return_value=fake) as run_mock,
        ):
            BACKUP.prune_repo(
                self.primary,
                {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12},
                dry_run=False,
            )
        args = run_mock.call_args.args[1]
        self.assertEqual(args[0], "forget")
        self.assertIn("--tag", args)
        self.assertIn("atlas-dr", args)
        self.assertIn("--keep-daily", args)
        self.assertIn("7", args)
        self.assertIn("--prune", args)

    def test_platform_tar_contains_manifest_and_secrets(self):
        (self.secrets / "desec-token").write_text("token\n")
        meta = {"format": BACKUP.FORMAT, "run_id": "20260101T000000Z", "guests": {}}
        with (
            mock.patch.object(
                BACKUP, "incusos_system_backup_bytes", return_value=b"system"
            ),
            mock.patch.object(BACKUP, "git_bundle_bytes", return_value=b"bundle"),
            mock.patch.object(BACKUP, "collect_host_info", return_value={"ok": True}),
        ):
            buf = io.BytesIO()
            BACKUP.stream_platform_tar(meta, buf)
        buf.seek(0)
        with tarfile.open(fileobj=buf) as tar:
            names = set(tar.getnames())
            self.assertIn("manifest.json", names)
            self.assertIn("site.env", names)
            self.assertIn("secrets.tar", names)
            self.assertIn("tofu-state.tar", names)
            self.assertIn("git.bundle", names)
            self.assertIn("mgmt-client.crt", names)
            self.assertIn("mgmt-client.key", names)
            self.assertIn("incusos-system-backup.tar.gz", names)
            manifest = json.loads(tar.extractfile("manifest.json").read())
            self.assertEqual(manifest["run_id"], meta["run_id"])

    def test_custom_volumes_skips_incus_internal_backup_volume(self):
        responses = {
            ("config", "get", "storage.backups_volume"): SimpleNamespace(
                returncode=0, stdout="local/backups\n", stderr=""
            ),
            ("config", "get", "storage.images_volume"): SimpleNamespace(
                returncode=0, stdout="local/images\n", stderr=""
            ),
            ("config", "get", "storage.logs_volume"): SimpleNamespace(
                returncode=0, stdout="local/logs\n", stderr=""
            ),
            ("storage", "volume", "list", "local", "--format", "json"): SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    [
                        {"name": "backups", "type": "custom"},
                        {"name": "images", "type": "custom"},
                        {"name": "logs", "type": "custom"},
                        {"name": "data", "type": "custom"},
                        {"name": "root", "type": "container"},
                    ]
                ),
                stderr="",
            ),
        }
        orig_custom = BACKUP_ORIG_CUSTOM_VOLUMES

        def fake_incus(args, timeout=120, check=True):
            return responses[tuple(args)]

        with (
            mock.patch.object(BACKUP, "custom_volumes", orig_custom),
            mock.patch.object(BACKUP, "incus", side_effect=fake_incus),
        ):
            names = BACKUP.custom_volumes()
        self.assertEqual(names, ["data"])

    def test_target_init_initializes_uninitialized_local_repo(self):
        with (
            mock.patch.object(BACKUP.rt, "repo_initialized", return_value=(False, "")),
            mock.patch.object(BACKUP.rt, "init_repo") as init_mock,
            mock.patch.object(BACKUP.rt, "snapshots", return_value=[]),
        ):
            rc = BACKUP.cmd_target_init(SimpleNamespace(name="odroid"))
        self.assertEqual(rc, 0)
        init_mock.assert_called_once()
        self.assertIsNone(init_mock.call_args.kwargs["source_cfg"])

    def test_target_init_mirror_copies_chunker_params(self):
        RT.save_target(self.targets / "offsite.json", self.mirror)
        with (
            mock.patch.object(BACKUP.rt, "repo_initialized", return_value=(False, "")),
            mock.patch.object(BACKUP.rt, "init_repo") as init_mock,
            mock.patch.object(BACKUP.rt, "snapshots", return_value=[]),
        ):
            rc = BACKUP.cmd_target_init(SimpleNamespace(name="offsite"))
        self.assertEqual(rc, 0)
        self.assertEqual(init_mock.call_args.kwargs["source_cfg"]["name"], "odroid")


class BackupProgressTests(unittest.TestCase):
    def test_restic_backup_command_logs_progress_and_completion(self):
        with tempfile.TemporaryDirectory() as td:
            pass_file, _key, _known = make_target_files(td)
            cfg = {
                "format": RT.FORMAT,
                "name": "local",
                "kind": "local",
                "role": "primary",
                "repo": str(Path(td) / "repo"),
                "password_file": str(pass_file),
            }
            snapshot = "a" * 64
            summary = {
                "message_type": "summary",
                "snapshot_id": snapshot,
                "total_bytes_processed": 40 * 1048576,
                "data_added": 12 * 1048576,
                "data_added_packed": 10 * 1048576,
            }

            def fake_stream(target, args, *, timeout=3600, on_json=None):
                if on_json is not None:
                    on_json({"message_type": "status", "bytes_done": 10 * 1048576})
                    on_json({"message_type": "status", "bytes_done": 20 * 1048576})
                    on_json(summary)
                return SimpleNamespace(
                    returncode=0,
                    stdout=(json.dumps(summary) + "\n").encode(),
                    stderr=b"",
                )

            with (
                mock.patch.object(RT, "run_restic_stream", side_effect=fake_stream),
                mock.patch.object(BACKUP, "PROGRESS_INTERVAL", 0),
                mock.patch.object(BACKUP, "log") as log_mock,
            ):
                sid = BACKUP.restic_backup_command(
                    cfg,
                    "guests/demo.tar",
                    ["true"],
                    run_id="20260101T000000Z",
                    host="atlas",
                    extra_tag="guest:demo",
                )
            self.assertEqual(sid, snapshot)
            messages = [call.args[0] for call in log_mock.call_args_list]
            self.assertTrue(
                any(
                    "backup guests/demo.tar: 10.0 MiB read" in m and "MiB/s" in m
                    for m in messages
                )
            )
            self.assertTrue(
                any(
                    "backup guests/demo.tar: done in" in m
                    and "40.0 MiB read" in m
                    and "12.0 MiB added" in m
                    and "10.0 MiB stored" in m
                    for m in messages
                )
            )


if __name__ == "__main__":
    unittest.main()
