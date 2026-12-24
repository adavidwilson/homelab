#!/usr/bin/env python3
"""Unit tests for reconcile.py scoping and state machine with mocked tools."""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "homelab_reconcile", ROOT / "scripts" / "reconcile.py"
)
reconcile = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reconcile)


def sample_catalog():
    return {
        "lab_domain": "lab.example.test",
        "guests": {
            "mgmt": {"role": "management", "ipv4": "10.10.0.2"},
            "caddy": {"role": "caddy", "ipv4": "10.10.0.10"},
            "dns": {"role": "dns", "ipv4": "10.10.0.53"},
            "monitoring": {"role": "monitoring", "ipv4": "10.10.0.20"},
            "hermes": {"role": "hermes", "ipv4": "10.10.0.40"},
            "test-app": {"role": "example", "ipv4": "10.10.0.60"},
        },
        "http_services": [],
        "dns_records": [],
    }


class ScopeTests(unittest.TestCase):
    def run_scope(self, files, cfg=None, base_cfg=None, base=None, head=None):
        cfg = cfg or sample_catalog()
        base_cfg = base_cfg or cfg
        base = base or "a" * 40
        head = head or "b" * 40

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return "\n".join(files) + ("\n" if files else "")
            raise AssertionError(f"unexpected run: {cmd}")

        with (
            mock.patch.object(reconcile, "run", side_effect=fake_run),
            mock.patch.object(reconcile, "_config_at", side_effect=[base_cfg, cfg]),
        ):
            return reconcile.compute_change_scope(base, head)

    def test_role_change_targets_only_guests_with_that_role(self):
        scope = self.run_scope(["ansible/roles/monitoring/tasks/main.yml"])
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], {"monitoring"})
        self.assertFalse(scope["manual_mgmt"])

    def test_management_role_is_manual_mgmt(self):
        scope = self.run_scope(["ansible/roles/management/tasks/main.yml"])
        self.assertTrue(scope["manual_mgmt"])
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], set())

    def test_mgmt_setup_bundle_is_manual_mgmt(self):
        scope = self.run_scope(["mgmt/files/lib.py"])
        self.assertTrue(scope["manual_mgmt"])
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], set())

    def test_docs_and_dev_only_files_are_noop(self):
        scope = self.run_scope(
            [
                "README.md",
                "AGENTS.md",
                "docs/architecture.md",
                "mgmt/README.md",
                "mise.toml",
                ".containerignore",
                "bin/mise",
                "env/dev/Containerfile",
                "env/toolchain/versions.env",
            ]
        )
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], set())
        self.assertFalse(scope["manual_mgmt"])
        self.assertFalse(scope["catalog_changed"])
        self.assertEqual(scope["notes"], [])

    def test_base_role_shared_all_targets_all_service_guests(self):
        scope = self.run_scope(["ansible/roles/base/tasks/main.yml"])
        self.assertTrue(scope["shared_all"])
        self.assertEqual(
            scope["targets"],
            {"caddy", "dns", "monitoring", "hermes", "test-app"},
        )

    def test_shared_ansible_file_shared_all(self):
        scope = self.run_scope(["ansible/ansible.cfg"])
        self.assertTrue(scope["shared_all"])
        self.assertIn("hermes", scope["targets"])

    def test_unknown_file_falls_back_to_shared_all(self):
        scope = self.run_scope(["unexpected.file"])
        self.assertTrue(scope["shared_all"])
        self.assertIn("hermes", scope["targets"])

    def test_catalog_guest_change_targets_guest_and_related_roles(self):
        changed = sample_catalog()
        changed["guests"]["monitoring"]["memory"] = "3GiB"
        changed["http_services"] = [{"name": "grafana", "guest": "monitoring"}]
        changed["dns_records"] = [{"name": "extra", "ip": "10.10.0.20"}]
        scope = self.run_scope(
            ["config/homelab.yaml"], cfg=changed, base_cfg=sample_catalog()
        )
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], {"monitoring", "caddy", "dns"})
        self.assertEqual(scope["modified_from_catalog"], {"monitoring"})

    def test_no_applied_commit_targets_all(self):
        with mock.patch.object(reconcile, "run") as run_mock:
            scope = reconcile.compute_change_scope(None, "b" * 40)
        run_mock.assert_not_called()
        self.assertTrue(scope["shared_all"])
        self.assertEqual(scope["targets"], set())

    def test_semantic_render_firewall_change_targets_only_changed_guest(self):
        base_gv = {
            "guest_firewall": {"monitoring": [{"port": 3000}]},
            "guest_ips": {"monitoring": "10.10.0.20"},
            "guest_roles": {"monitoring": "monitoring"},
            "http_services": [],
            "dns_records": [],
        }
        head_gv = dict(base_gv)
        head_gv["guest_firewall"] = {"monitoring": [{"port": 3000}, {"port": 3100}]}
        empty_inv = {"all": {"hosts": {}, "children": {}}}

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return "scripts/render_config.py\n"
            raise AssertionError(cmd)

        with (
            mock.patch.object(reconcile, "run", side_effect=fake_run),
            mock.patch.object(reconcile, "_config_at", return_value=sample_catalog()),
            mock.patch.object(
                reconcile,
                "_render_commit_outputs",
                side_effect=[(base_gv, empty_inv), (head_gv, empty_inv)],
            ),
        ):
            scope = reconcile.compute_change_scope("a" * 40, "b" * 40)
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], {"monitoring"})

    def test_semantic_render_global_change_falls_back_to_all(self):
        base_gv = {"site_timezone": "UTC", "guest_firewall": {}}
        head_gv = {"site_timezone": "America/New_York", "guest_firewall": {}}
        empty_inv = {"all": {"hosts": {}, "children": {}}}

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return "scripts/render_config.py\n"
            raise AssertionError(cmd)

        with (
            mock.patch.object(reconcile, "run", side_effect=fake_run),
            mock.patch.object(reconcile, "_config_at", return_value=sample_catalog()),
            mock.patch.object(
                reconcile,
                "_render_commit_outputs",
                side_effect=[(base_gv, empty_inv), (head_gv, empty_inv)],
            ),
        ):
            scope = reconcile.compute_change_scope("a" * 40, "b" * 40)
        self.assertTrue(scope["shared_all"])

    def run_versions_scope(self, base_text, head_text, role_map):
        from types import SimpleNamespace

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return "versions.lock\n"
            if cmd[:2] == ["git", "show"] and cmd[2].endswith(":versions.lock"):
                return base_text if cmd[2].startswith("a") else head_text
            raise AssertionError(cmd)

        def fake_subproc(cmd, **kwargs):
            if cmd[:2] == ["git", "grep"]:
                key = cmd[4]
                return SimpleNamespace(
                    returncode=0 if key in role_map else 1,
                    stdout=role_map.get(key, ""),
                    stderr="",
                )
            raise AssertionError(cmd)

        with (
            mock.patch.object(reconcile, "run", side_effect=fake_run),
            mock.patch.object(reconcile, "_config_at", return_value=sample_catalog()),
            mock.patch.object(reconcile.subprocess, "run", side_effect=fake_subproc),
        ):
            return reconcile.compute_change_scope("a" * 40, "b" * 40)

    def test_versions_lock_monitoring_bump_targets_monitoring_only(self):
        base = "PROMETHEUS_VERSION=3.17.0\nPROMETHEUS_SHA256=aaa\n"
        head = "PROMETHEUS_VERSION=3.18.0\nPROMETHEUS_SHA256=bbb\n"
        scope = self.run_versions_scope(
            base,
            head,
            {
                "prometheus_version": "HEAD:ansible/roles/monitoring/tasks/main.yml\n",
                "prometheus_sha256": "HEAD:ansible/roles/monitoring/tasks/main.yml\n",
            },
        )
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], {"monitoring"})
        self.assertFalse(scope["manual_mgmt"])

    def test_versions_lock_hermes_commit_targets_hermes(self):
        scope = self.run_versions_scope(
            "HERMES_AGENT_COMMIT=aaa\n",
            "HERMES_AGENT_COMMIT=bbb\n",
            {"hermes_agent_commit": "HEAD:ansible/roles/hermes/tasks/main.yml\n"},
        )
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], {"hermes"})

    def test_versions_lock_management_version_is_manual_mgmt(self):
        scope = self.run_versions_scope(
            "TOFU_VERSION=1.0\n",
            "TOFU_VERSION=1.1\n",
            {"tofu_version": "HEAD:ansible/roles/management/tasks/main.yml\n"},
        )
        self.assertTrue(scope["manual_mgmt"])
        self.assertEqual(scope["targets"], set())

    def test_versions_lock_build_only_bump_targets_nothing(self):
        scope = self.run_versions_scope(
            "GO_VERSION=1.27.5\n",
            "GO_VERSION=1.27.6\n",
            {},
        )
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], set())

    def test_site_play_change_targets_role(self):
        base_play = {
            "name": "Provision monitoring guest",
            "hosts": "role_monitoring",
            "roles": ["base", "monitoring"],
        }
        head_play = dict(base_play, tags=["monitoring"])

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return "ansible/playbooks/site.yml\n"
            if cmd[:2] == ["git", "show"] and cmd[2].endswith(
                ":ansible/playbooks/site.yml"
            ):
                return json.dumps([base_play if cmd[2].startswith("a") else head_play])
            raise AssertionError(cmd)

        with (
            mock.patch.object(reconcile, "run", side_effect=fake_run),
            mock.patch.object(
                reconcile,
                "_config_at",
                return_value=sample_catalog(),
            ),
            mock.patch.object(reconcile, "_load_config_text", side_effect=json.loads),
        ):
            scope = reconcile.compute_change_scope("a" * 40, "b" * 40)
        self.assertFalse(scope["shared_all"])
        self.assertEqual(scope["targets"], {"monitoring"})


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = Path(self.td.name)
        self.old = {
            name: getattr(reconcile, name)
            for name in (
                "REPO",
                "STATE_DIR",
                "APPLIED_COMMIT",
                "DIRTY_MARKER",
                "LOCK",
                "STATUS",
                "LOG",
            )
        }
        reconcile.REPO = self.tmp / "repo"
        reconcile.STATE_DIR = self.tmp / "state"
        reconcile.APPLIED_COMMIT = reconcile.STATE_DIR / "applied-commit"
        reconcile.DIRTY_MARKER = reconcile.STATE_DIR / "reconcile-dirty"
        reconcile.LOCK = reconcile.STATE_DIR / "reconcile.lock"
        reconcile.STATUS = reconcile.STATE_DIR / "reconcile-status.json"
        reconcile.LOG = self.tmp / "log" / "reconcile.log"
        (reconcile.REPO / "tofu").mkdir(parents=True)
        (reconcile.REPO / "tofu" / "terraform.tfstate").write_text("{}\n")

    def tearDown(self):
        for name, value in self.old.items():
            setattr(reconcile, name, value)
        self.td.cleanup()

    def approve(self, kind, commit, content=None):
        path = reconcile.STATE_DIR / "approvals" / kind / f"{commit}.approved"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if content is not None else commit + "\n")
        return path

    def run_main(
        self,
        *,
        applied=None,
        commit="b" * 40,
        changed=False,
        scope=None,
        scope_fn=None,
        plan=None,
        health=None,
        fail_on=None,
        args=None,
    ):
        if applied is not None:
            reconcile.write_applied_commit(applied)
        scope = scope or {
            "shared_all": False,
            "targets": set(),
            "manual_mgmt": False,
            "catalog_changed": False,
            "created_from_catalog": set(),
            "modified_from_catalog": set(),
            "removed_from_catalog": set(),
            "notes": [],
        }
        plan = plan or {"resource_changes": []}
        health = health or {"incus_api": "pass"}
        calls = []
        orig_path = Path

        def fake_path(p):
            s = str(p)
            if s.startswith("/var/lib/homelab/"):
                return self.tmp / "state" / s.rsplit("/", 1)[-1]
            return orig_path(s)

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            joined = " ".join(str(c) for c in cmd)
            if "scripts/health_checks.py" in joined:
                if fail_on and fail_on in joined:
                    raise RuntimeError(f"injected failure: {fail_on}")
                return json.dumps(health)
            if "scripts/render_config.py" in joined:
                return ""
            if "tofu" in cmd and "validate" in cmd:
                return ""
            if "ansible-playbook" in cmd and "--syntax-check" in cmd:
                return ""
            if fail_on and fail_on in joined:
                raise RuntimeError(f"injected failure: {fail_on}")
            if "tofu" in cmd and "plan" in cmd:
                return ""
            if "tofu" in cmd and "show" in cmd and "-json" in cmd:
                return json.dumps(plan)
            if "tofu" in cmd and "apply" in cmd:
                return ""
            if "ansible-playbook" in cmd and "playbooks/site.yml" in joined:
                return ""
            raise AssertionError(f"unexpected command: {cmd}")

        argv = ["reconcile.py", "--once"] + (args or [])
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(reconcile, "Path", side_effect=fake_path),
            mock.patch.object(reconcile, "git_sync", return_value=(commit, changed)),
            mock.patch.object(
                reconcile,
                "compute_change_scope",
                side_effect=scope_fn if scope_fn else None,
                return_value=None if scope_fn else scope,
            ),
            mock.patch.object(reconcile, "run", side_effect=fake_run),
            mock.patch.object(reconcile, "log"),
            mock.patch.dict(
                os.environ, {"HOMELAB_RECONCILE_REEXEC": commit}, clear=False
            ),
        ):
            rc = reconcile.main()
        status = json.loads(reconcile.STATUS.read_text())
        return rc, status, calls

    def test_no_change_runs_render_and_health_only(self):
        applied = "a" * 40
        rc, status, calls = self.run_main(applied=applied, commit=applied)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(status["applied_commit"], applied)
        self.assertFalse(any("tofu" in c for c in calls))
        self.assertFalse(any("ansible-playbook" in c for c in calls))
        self.assertEqual(reconcile.read_applied_commit(), applied)

    def test_empty_plan_scoped_change_runs_scoped_ansible_and_records_applied(self):
        applied = "a" * 40
        commit = "b" * 40
        scope = {
            "shared_all": False,
            "targets": {"monitoring"},
            "manual_mgmt": False,
            "catalog_changed": False,
            "created_from_catalog": set(),
            "modified_from_catalog": set(),
            "removed_from_catalog": set(),
            "notes": [],
        }
        rc, status, calls = self.run_main(applied=applied, commit=commit, scope=scope)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(reconcile.read_applied_commit(), commit)
        ansible = [
            c for c in calls if "ansible-playbook" in c and "--syntax-check" not in c
        ]
        site_calls = [c for c in ansible if "playbooks/site.yml" in " ".join(c)]
        self.assertEqual(len(site_calls), 1)
        self.assertIn("--limit", site_calls[0])
        self.assertEqual(
            site_calls[0][site_calls[0].index("--limit") + 1], "monitoring"
        )
        self.assertFalse(any("apply" in c and "tofu" in c for c in calls))

    def test_shared_all_runs_ansible_without_limit(self):
        applied = "a" * 40
        commit = "b" * 40
        scope = {
            "shared_all": True,
            "targets": {"caddy", "dns", "monitoring", "hermes", "test-app"},
            "manual_mgmt": False,
            "catalog_changed": False,
            "created_from_catalog": set(),
            "modified_from_catalog": set(),
            "removed_from_catalog": set(),
            "notes": [],
        }
        rc, status, calls = self.run_main(applied=applied, commit=commit, scope=scope)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(reconcile.read_applied_commit(), commit)
        site_calls = [
            c
            for c in calls
            if "ansible-playbook" in c
            and "--syntax-check" not in c
            and "playbooks/site.yml" in " ".join(c)
        ]
        self.assertEqual(len(site_calls), 1)
        self.assertNotIn("--limit", site_calls[0])

    def test_docs_only_change_records_applied_without_ansible(self):
        applied = "a" * 40
        commit = "b" * 40
        rc, status, calls = self.run_main(applied=applied, commit=commit, scope=None)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(reconcile.read_applied_commit(), commit)
        self.assertFalse(
            any("ansible-playbook" in c and "--syntax-check" not in c for c in calls)
        )
        self.assertFalse(any("tofu" in c and "apply" in c for c in calls))

    def test_safe_plan_applies_tofu_then_scoped_ansible(self):
        applied = "a" * 40
        commit = "b" * 40
        plan = {
            "resource_changes": [
                {
                    "address": 'incus_instance.guest["monitoring"]',
                    "change": {"actions": ["update"]},
                }
            ]
        }
        scope = {
            "shared_all": False,
            "targets": {"monitoring"},
            "manual_mgmt": False,
            "catalog_changed": True,
            "created_from_catalog": set(),
            "modified_from_catalog": {"monitoring"},
            "removed_from_catalog": set(),
            "notes": [],
        }
        rc, status, calls = self.run_main(
            applied=applied, commit=commit, scope=scope, plan=plan
        )
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(reconcile.read_applied_commit(), commit)
        apply_idx = next(i for i, c in enumerate(calls) if "tofu" in c and "apply" in c)
        ansible_idx = next(
            i
            for i, c in enumerate(calls)
            if "ansible-playbook" in c
            and "--syntax-check" not in c
            and "playbooks/site.yml" in " ".join(c)
        )
        self.assertLess(apply_idx, ansible_idx)
        self.assertIn("--limit", calls[ansible_idx])

    def test_destructive_plan_stops_needs_approval(self):
        applied = "a" * 40
        commit = "b" * 40
        plan = {
            "resource_changes": [
                {
                    "address": 'incus_instance.guest["test-app"]',
                    "change": {"actions": ["delete", "create"]},
                }
            ]
        }
        rc, status, calls = self.run_main(applied=applied, commit=commit, plan=plan)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "needs_approval")
        self.assertEqual(status["applied_commit"], applied)
        self.assertEqual(reconcile.read_applied_commit(), applied)
        self.assertFalse(any("tofu" in c and "apply" in c for c in calls))
        self.assertFalse(
            any("ansible-playbook" in c and "--syntax-check" not in c for c in calls)
        )

    def test_manual_mgmt_stops_needs_manual_mgmt(self):
        applied = "a" * 40
        commit = "b" * 40
        scope = {
            "shared_all": False,
            "targets": set(),
            "manual_mgmt": True,
            "catalog_changed": False,
            "created_from_catalog": set(),
            "modified_from_catalog": set(),
            "removed_from_catalog": set(),
            "notes": [],
        }
        rc, status, calls = self.run_main(applied=applied, commit=commit, scope=scope)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "needs_manual_mgmt")
        self.assertEqual(status["applied_commit"], applied)
        self.assertEqual(reconcile.read_applied_commit(), applied)
        self.assertFalse(any("tofu" in c and "apply" in c for c in calls))
        self.assertFalse(
            any("ansible-playbook" in c and "--syntax-check" not in c for c in calls)
        )

    def test_destructive_approval_for_commit_allows_apply_and_is_consumed(self):
        applied = "a" * 40
        commit = "b" * 40
        approval = self.approve("destructive", commit)
        plan = {
            "resource_changes": [
                {
                    "address": 'incus_instance.guest["test-app"]',
                    "change": {"actions": ["delete", "create"]},
                }
            ]
        }
        rc, status, calls = self.run_main(applied=applied, commit=commit, plan=plan)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(reconcile.read_applied_commit(), commit)
        self.assertFalse(approval.exists())
        self.assertTrue(any("tofu" in c and "apply" in c for c in calls))

    def test_destructive_approval_for_other_commit_does_not_apply(self):
        applied = "a" * 40
        commit = "b" * 40
        self.approve("destructive", "c" * 40)
        plan = {
            "resource_changes": [
                {
                    "address": 'incus_instance.guest["test-app"]',
                    "change": {"actions": ["delete"]},
                }
            ]
        }
        rc, status, calls = self.run_main(applied=applied, commit=commit, plan=plan)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "needs_approval")
        self.assertEqual(reconcile.read_applied_commit(), applied)
        self.assertFalse(any("tofu" in c and "apply" in c for c in calls))

    def test_manual_mgmt_approval_allows_scoped_apply_and_is_consumed(self):
        applied = "a" * 40
        commit = "b" * 40
        approval = self.approve("manual-mgmt", commit)
        scope = {
            "shared_all": False,
            "targets": {"monitoring"},
            "manual_mgmt": True,
            "catalog_changed": False,
            "created_from_catalog": set(),
            "modified_from_catalog": set(),
            "removed_from_catalog": set(),
            "notes": [],
        }
        rc, status, calls = self.run_main(applied=applied, commit=commit, scope=scope)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(reconcile.read_applied_commit(), commit)
        self.assertFalse(approval.exists())
        site_calls = [
            c
            for c in calls
            if "ansible-playbook" in c
            and "--syntax-check" not in c
            and "playbooks/site.yml" in " ".join(c)
        ]
        self.assertEqual(len(site_calls), 1)
        self.assertEqual(
            site_calls[0][site_calls[0].index("--limit") + 1], "monitoring"
        )

    def test_manual_mgmt_approval_requires_matching_kind(self):
        applied = "a" * 40
        commit = "b" * 40
        self.approve("destructive", commit)
        scope = {
            "shared_all": False,
            "targets": set(),
            "manual_mgmt": True,
            "catalog_changed": False,
            "created_from_catalog": set(),
            "modified_from_catalog": set(),
            "removed_from_catalog": set(),
            "notes": [],
        }
        rc, status, _ = self.run_main(applied=applied, commit=commit, scope=scope)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "needs_manual_mgmt")
        self.assertEqual(reconcile.read_applied_commit(), applied)

    def test_approval_file_must_match_commit_content(self):
        applied = "a" * 40
        commit = "b" * 40
        self.approve("destructive", commit, content="wrong\n")
        plan = {
            "resource_changes": [
                {
                    "address": 'incus_instance.guest["test-app"]',
                    "change": {"actions": ["delete"]},
                }
            ]
        }
        rc, status, _ = self.run_main(applied=applied, commit=commit, plan=plan)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "needs_approval")

    def test_apply_failure_keeps_baseline_and_marks_dirty(self):
        applied = "a" * 40
        commit = "b" * 40
        plan = {
            "resource_changes": [
                {
                    "address": 'incus_instance.guest["test-app"]',
                    "change": {"actions": ["create"]},
                }
            ]
        }
        rc, status, _ = self.run_main(
            applied=applied,
            commit=commit,
            plan=plan,
            fail_on="tofu -chdir=tofu apply",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["step"], "apply")
        self.assertEqual(reconcile.read_applied_commit(), applied)
        self.assertEqual(status["applied_commit"], applied)
        self.assertTrue(reconcile.dirty_marker_exists())

    def test_ansible_failure_keeps_baseline_and_marks_dirty(self):
        applied = "a" * 40
        commit = "b" * 40
        scope = {
            "shared_all": False,
            "targets": {"monitoring"},
            "manual_mgmt": False,
            "catalog_changed": False,
            "created_from_catalog": set(),
            "modified_from_catalog": set(),
            "removed_from_catalog": set(),
            "notes": [],
        }
        rc, status, _ = self.run_main(
            applied=applied,
            commit=commit,
            scope=scope,
            fail_on="playbooks/site.yml",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["step"], "ansible")
        self.assertEqual(reconcile.read_applied_commit(), applied)
        self.assertTrue(reconcile.dirty_marker_exists())

    def test_health_failure_records_error_after_applied(self):
        applied = "a" * 40
        commit = "b" * 40
        rc, status, _ = self.run_main(
            applied=applied,
            commit=commit,
            health={"incus_api": "fail"},
            fail_on="scripts/health_checks.py",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["step"], "health")
        self.assertEqual(reconcile.read_applied_commit(), commit)
        self.assertFalse(reconcile.dirty_marker_exists())

    def test_retry_after_failure_stays_scoped_to_affected_guests(self):
        applied = "a" * 40
        commit = "b" * 40
        scope = {
            "shared_all": False,
            "targets": {"monitoring"},
            "manual_mgmt": False,
            "catalog_changed": False,
            "created_from_catalog": set(),
            "modified_from_catalog": set(),
            "removed_from_catalog": set(),
            "notes": [],
        }
        rc, status, calls = self.run_main(
            applied=applied,
            commit=commit,
            scope=scope,
            fail_on="playbooks/site.yml",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(reconcile.read_applied_commit(), applied)
        self.assertTrue(reconcile.dirty_marker_exists())

        rc, status, calls = self.run_main(applied=applied, commit=commit, scope=scope)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(reconcile.read_applied_commit(), commit)
        self.assertFalse(reconcile.dirty_marker_exists())
        site_calls = [
            c
            for c in calls
            if "ansible-playbook" in c
            and "--syntax-check" not in c
            and "playbooks/site.yml" in " ".join(c)
        ]
        self.assertEqual(len(site_calls), 1)
        self.assertIn("--limit", site_calls[0])
        self.assertEqual(
            site_calls[0][site_calls[0].index("--limit") + 1], "monitoring"
        )

    def test_retry_keeps_manual_mgmt_gate(self):
        applied = "a" * 40
        commit = "b" * 40
        scope = {
            "shared_all": False,
            "targets": {"monitoring"},
            "manual_mgmt": True,
            "catalog_changed": False,
            "created_from_catalog": set(),
            "modified_from_catalog": set(),
            "removed_from_catalog": set(),
            "notes": [],
        }
        approval = self.approve("manual-mgmt", commit)
        rc, status, _ = self.run_main(
            applied=applied,
            commit=commit,
            scope=scope,
            fail_on="playbooks/site.yml",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(reconcile.read_applied_commit(), applied)
        self.assertTrue(reconcile.dirty_marker_exists())
        self.assertTrue(approval.exists())  # consumed only on success
        approval.unlink()

        rc, status, calls = self.run_main(applied=applied, commit=commit, scope=scope)
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "needs_manual_mgmt")
        self.assertEqual(reconcile.read_applied_commit(), applied)
        self.assertTrue(reconcile.dirty_marker_exists())
        self.assertFalse(
            any("ansible-playbook" in c and "--syntax-check" not in c for c in calls)
        )

    def test_dirty_targets_union_applied_to_dirty_and_head(self):
        applied, dirty_commit, head = "a" * 40, "b" * 40, "c" * 40
        scopes = {
            dirty_commit: {
                "shared_all": False,
                "targets": {"monitoring"},
                "manual_mgmt": False,
                "catalog_changed": False,
                "created_from_catalog": set(),
                "modified_from_catalog": set(),
                "removed_from_catalog": set(),
                "notes": [],
            },
            head: {
                "shared_all": False,
                "targets": {"caddy"},
                "manual_mgmt": False,
                "catalog_changed": False,
                "created_from_catalog": set(),
                "modified_from_catalog": set(),
                "removed_from_catalog": set(),
                "notes": [],
            },
        }
        reconcile.write_dirty_marker(dirty_commit)
        rc, status, calls = self.run_main(
            applied=applied,
            commit=head,
            scope_fn=lambda base, h: scopes[h],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(reconcile.read_applied_commit(), head)
        self.assertFalse(reconcile.dirty_marker_exists())
        site = [
            c
            for c in calls
            if "ansible-playbook" in c
            and "--syntax-check" not in c
            and "playbooks/site.yml" in " ".join(c)
        ]
        self.assertEqual(len(site), 1)
        self.assertIn("--limit", site[0])
        self.assertEqual(site[0][site[0].index("--limit") + 1], "caddy,monitoring")

    def test_dirty_head_equals_applied_uses_dirty_targets(self):
        applied, dirty_commit = "a" * 40, "b" * 40

        def scope_fn(base, h):
            targets = {"monitoring"} if h == dirty_commit else set()
            return {
                "shared_all": False,
                "targets": targets,
                "manual_mgmt": False,
                "catalog_changed": False,
                "created_from_catalog": set(),
                "modified_from_catalog": set(),
                "removed_from_catalog": set(),
                "notes": [],
            }

        reconcile.write_applied_commit(applied)
        reconcile.write_dirty_marker(dirty_commit)
        rc, status, calls = self.run_main(
            applied=applied, commit=applied, scope_fn=scope_fn
        )
        self.assertEqual(rc, 0)
        self.assertEqual(status["state"], "healthy")
        self.assertEqual(reconcile.read_applied_commit(), applied)
        self.assertFalse(reconcile.dirty_marker_exists())
        site = [
            c
            for c in calls
            if "ansible-playbook" in c
            and "--syntax-check" not in c
            and "playbooks/site.yml" in " ".join(c)
        ]
        self.assertEqual(len(site), 1)
        self.assertIn("--limit", site[0])
        self.assertEqual(site[0][site[0].index("--limit") + 1], "monitoring")

    def test_invalid_dirty_marker_is_error(self):
        applied = "a" * 40
        reconcile.write_applied_commit(applied)
        reconcile.DIRTY_MARKER.write_text("not-a-sha\n")
        rc, status, _calls = self.run_main(applied=applied, commit=applied)
        self.assertEqual(rc, 1)
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["step"], "dirty")
        self.assertTrue(reconcile.dirty_marker_exists())


class ApprovalCommandTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location(
            "homelab_approve", ROOT / "scripts" / "homelab_approve.py"
        )
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        self.td = tempfile.TemporaryDirectory()
        self.tmp = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_record_and_revoke_approval(self):
        commit = "d" * 40
        path = self.mod.record_approval("destructive", commit, self.tmp)
        self.assertTrue(path.exists())
        self.assertEqual(path.read_text().splitlines()[0], commit)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(path.parent).st_mode & 0o777, 0o700)
        self.mod.revoke_approval("destructive", commit, self.tmp)
        self.assertFalse(path.exists())

    def test_rejects_invalid_kind_and_commit(self):
        with self.assertRaises(ValueError):
            self.mod.approval_file("bogus", "d" * 40, self.tmp)
        with self.assertRaises(ValueError):
            self.mod.approval_file("destructive", "not-a-sha", self.tmp)

    def test_main_requires_root(self):
        with (
            mock.patch.object(self.mod.os, "geteuid", return_value=1000),
            mock.patch("sys.stderr"),
        ):
            rc = self.mod.main(["destructive", "d" * 40])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
