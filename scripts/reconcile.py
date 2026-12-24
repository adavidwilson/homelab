#!/usr/bin/env python3
"""Scheduled Git reconciliation for the homelab management guest.

Flow:
  1. Fetch the configured branch from origin (local bare repo).
  2. Fast-forward the working tree if there are changes (never discard local state).
  3. Validate configuration (render_config.py, tofu validate, ansible syntax).
  4. Generate an OpenTofu plan and classify changes.
  5. Refuse destructive plans (delete/replace) unless explicitly approved.
  6. Apply safe plans, run Ansible only for what changed, run health checks.
  7. Record status in /var/lib/homelab/reconcile-status.json and the journal.

The last fully applied commit is tracked in /var/lib/homelab/applied-commit.
A commit is only recorded as applied after OpenTofu apply and Ansible both
succeed, even when the plan is empty (for example a role-only change). Health
status is reported separately and never masks a failed or incomplete apply.
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - management guest has python3-yaml
    yaml = None

REPO = Path("/srv/homelab")
STATE_DIR = Path("/var/lib/homelab")
APPLIED_COMMIT = STATE_DIR / "applied-commit"
DIRTY_MARKER = STATE_DIR / "reconcile-dirty"
LOCK = STATE_DIR / "reconcile.lock"
STATUS = STATE_DIR / "reconcile-status.json"
LOG = Path("/var/log/homelab/reconcile.log")
BRANCH = "main"
SAFE_ACTIONS = {"no-op", "create", "update", "read"}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
GUEST_ADDR_RE = re.compile(r'^incus_instance\.guest\["([^"]+)"\]$')

KNOWN_NO_ANSIBLE_FILES = {
    ".containerignore",
    ".gitattributes",
    ".gitignore",
    ".markdownlint.json",
    ".yamllint",
    "LICENSE",
    "NOTICE",
    "Makefile",
    "README.md",
    "site.env.example",
    "upstream.lock",
}
SHARED_ANSIBLE_FILES = {
    "ansible/ansible.cfg",
    "ansible/requirements.yml",
}


def log(msg):
    line = time.strftime("[%Y-%m-%dT%H:%M:%SZ] ", time.gmtime()) + msg
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(line + "\n")


def run(cmd, cwd=REPO, timeout=1800, capture=True):
    p = subprocess.run(
        cmd,
        cwd=str(cwd),
        check=False,
        text=True,
        capture_output=capture,
        timeout=timeout,
    )
    if p.returncode != 0:
        raise RuntimeError(
            f"command failed ({p.returncode}): {' '.join(cmd)}\n{(p.stdout or '')[-1500:]}\n{(p.stderr or '')[-1500:]}"
        )
    return p.stdout if capture else ""


def read_applied_commit():
    try:
        value = APPLIED_COMMIT.read_text().strip()
    except OSError:
        return None
    if SHA_RE.match(value):
        return value
    return None


def write_applied_commit(commit):
    if not SHA_RE.match(commit or ""):
        raise RuntimeError(f"refusing to record invalid applied commit: {commit!r}")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = APPLIED_COMMIT.with_suffix(".tmp")
    tmp.write_text(commit + "\n")
    os.chmod(tmp, 0o644)
    tmp.replace(APPLIED_COMMIT)


def dirty_marker_exists():
    return DIRTY_MARKER.exists()


def read_dirty_commit():
    try:
        value = DIRTY_MARKER.read_text().strip()
    except OSError:
        return None
    return value if SHA_RE.match(value) else None


def write_dirty_marker(commit):
    if not SHA_RE.match(commit or ""):
        raise RuntimeError(f"refusing to record invalid dirty commit: {commit!r}")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DIRTY_MARKER.with_suffix(".tmp")
    tmp.write_text(commit + "\n")
    os.chmod(tmp, 0o644)
    tmp.replace(DIRTY_MARKER)


def clear_dirty_marker():
    try:
        DIRTY_MARKER.unlink()
    except FileNotFoundError:
        pass


def approval_file(kind, commit):
    if kind not in ("manual-mgmt", "destructive"):
        raise ValueError(f"unknown approval kind: {kind}")
    if not SHA_RE.match(commit or ""):
        return None
    return STATE_DIR / "approvals" / kind / f"{commit}.approved"


def has_approval(kind, commit):
    path = approval_file(kind, commit)
    if path is None:
        return False
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return False
    return bool(lines) and lines[0].strip() == commit


def consume_approval(kind, commit):
    path = approval_file(kind, commit)
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def write_status(state, **extra):
    extra.setdefault("applied_commit", read_applied_commit())
    data = {
        "state": state,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **extra,
    }
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(STATUS)
    log(f"status={state} {json.dumps(extra, sort_keys=True)}")


def classify_plan(plan_json):
    plan = json.loads(plan_json)
    changes = plan.get("resource_changes", []) or []
    actions = []
    destructive = []
    for rc in changes:
        change = rc.get("change") or {}
        acts = change.get("actions") or []
        if acts == ["no-op"] or not acts:
            continue
        actions.append({"address": rc.get("address"), "actions": acts})
        if any(a not in SAFE_ACTIONS for a in acts):
            destructive.append({"address": rc.get("address"), "actions": acts})
    return actions, destructive


def plan_guest_actions(plan_json):
    plan = json.loads(plan_json)
    result = []
    for rc in plan.get("resource_changes", []) or []:
        m = GUEST_ADDR_RE.match(rc.get("address") or "")
        if not m:
            continue
        acts = (rc.get("change") or {}).get("actions") or []
        if acts == ["no-op"] or not acts:
            continue
        result.append({"name": m.group(1), "actions": acts})
    return result


def git_sync():
    run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "fetch",
            "--upload-pack=/usr/local/lib/homelab-ops/git-upload-pack-deploy",
            "origin",
            BRANCH,
        ],
        timeout=180,
    )
    local = run(["git", "rev-parse", "HEAD"]).strip()
    remote = run(["git", "rev-parse", f"origin/{BRANCH}"]).strip()
    if local == remote:
        return local, False
    status = run(["git", "status", "--porcelain"]).strip()
    if status:
        raise RuntimeError(
            "working tree has uncommitted changes; refusing to fast-forward"
        )
    run(["git", "merge", "--ff-only", f"origin/{BRANCH}"], timeout=180)
    return remote, True


def _load_config_text(text):
    if yaml is None:
        raise RuntimeError("PyYAML is required for change classification")
    return yaml.safe_load(text) or {}


def _config_at(commit):
    return _load_config_text(run(["git", "show", f"{commit}:config/homelab.yaml"]))


def _render_commit_outputs(commit):
    """Render config for a commit in a temp tree and return group_vars/inventory."""
    tmp = Path(tempfile.mkdtemp(prefix="scope-render-"))
    try:
        archive = subprocess.run(
            ["git", "archive", commit],
            cwd=str(REPO),
            check=True,
            capture_output=True,
        ).stdout
        subprocess.run(
            ["tar", "-x", "-C", str(tmp)],
            input=archive,
            check=True,
            capture_output=True,
        )
        shutil.copy2(REPO / "site.env", tmp / "site.env")
        subprocess.run(
            [
                sys.executable,
                str(tmp / "scripts" / "render_config.py"),
                "--homelab",
                str(tmp / "config" / "homelab.yaml"),
                "--site-env",
                str(tmp / "site.env"),
                "--out",
                str(tmp / "out"),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        gv = _load_config_text(
            (tmp / "out" / "inventory" / "group_vars" / "all.yml").read_text()
        )
        inv = _load_config_text((tmp / "out" / "inventory" / "hosts.yml").read_text())
        return gv, inv
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _add_existing_target(scope, base_guests, head_guests, name):
    if (
        name in head_guests
        and (head_guests.get(name) or {}).get("role") != "management"
    ):
        scope["targets"].add(name)
        if name in base_guests:
            scope["modified_from_catalog"].add(name)


def _semantic_render_scope(base, head, scope, base_cfg, head_cfg):
    try:
        gb, ib = _render_commit_outputs(base)
        gh, ih = _render_commit_outputs(head)
    except Exception as exc:  # noqa: BLE001
        scope["shared_all"] = True
        scope["notes"].append(f"render_config change could not be compared: {exc}")
        return
    base_guests = (base_cfg or {}).get("guests") or {}
    head_guests = (head_cfg or {}).get("guests") or {}
    per_guest_keys = {
        "guest_firewall",
        "guest_ips",
        "guest_roles",
        "http_services",
        "dns_records",
    }
    for key in set(gb) & set(gh):
        if key in per_guest_keys:
            continue
        if gb.get(key) != gh.get(key):
            scope["shared_all"] = True
            scope["notes"].append(f"rendered global config changed: {key}")
            return
    for key in set(gb) - set(gh):
        if key in per_guest_keys:
            continue
        # Removed rendered global key: ignore it only if no remaining role or
        # playbook references it; otherwise existing guests may be affected.
        ref = subprocess.run(
            [
                "git",
                "grep",
                "-q",
                "-F",
                key,
                head,
                "--",
                "ansible/roles",
                "ansible/playbooks",
            ],
            cwd=str(REPO),
            check=False,
        )
        if ref.returncode != 0:
            continue
        scope["shared_all"] = True
        scope["notes"].append(f"rendered global config key removed: {key}")
        return
    fb = gb.get("guest_firewall") or {}
    fh = gh.get("guest_firewall") or {}
    for name in set(fb) | set(fh):
        if fb.get(name) != fh.get(name):
            _add_existing_target(scope, base_guests, head_guests, name)
    for key in ("guest_ips", "guest_roles"):
        b = gb.get(key) or {}
        h = gh.get(key) or {}
        for name in set(b) | set(h):
            if b.get(name) != h.get(name):
                _add_existing_target(scope, base_guests, head_guests, name)
    if gb.get("http_services") != gh.get("http_services"):
        for name, guest in head_guests.items():
            if (guest or {}).get("role") == "caddy":
                _add_existing_target(scope, base_guests, head_guests, name)
    if gb.get("dns_records") != gh.get("dns_records"):
        for name, guest in head_guests.items():
            if (guest or {}).get("role") == "dns":
                _add_existing_target(scope, base_guests, head_guests, name)
    bh = (ib.get("all") or {}).get("hosts") or {}
    hh = (ih.get("all") or {}).get("hosts") or {}
    for name in set(bh) | set(hh):
        if bh.get(name) != hh.get(name):
            _add_existing_target(scope, base_guests, head_guests, name)
    bg = (ib.get("all") or {}).get("children") or {}
    hg = (ih.get("all") or {}).get("children") or {}
    for group in set(bg) | set(hg):
        if bg.get(group) != hg.get(group):
            if group.startswith("role_"):
                role = group[len("role_") :]
                if role == "management":
                    scope["manual_mgmt"] = True
                else:
                    for name, guest in head_guests.items():
                        if (guest or {}).get("role") == role:
                            _add_existing_target(scope, base_guests, head_guests, name)
            else:
                scope["shared_all"] = True
                scope["notes"].append(f"rendered inventory group changed: {group}")
                return


def _site_play_key(play):
    return (str(play.get("name") or ""), str(play.get("hosts") or ""))


def _semantic_site_scope(base, head, scope, base_cfg, head_cfg):
    try:
        base_doc = [
            x
            for x in (
                _load_config_text(
                    run(["git", "show", f"{base}:ansible/playbooks/site.yml"])
                )
                or []
            )
        ]
        head_doc = [
            x
            for x in (
                _load_config_text(
                    run(["git", "show", f"{head}:ansible/playbooks/site.yml"])
                )
                or []
            )
        ]
    except Exception as exc:  # noqa: BLE001
        scope["shared_all"] = True
        scope["notes"].append(f"site.yml could not be compared: {exc}")
        return
    bmap = {
        _site_play_key(p): json.dumps(p, sort_keys=True)
        for p in base_doc
        if isinstance(p, dict)
    }
    hmap = {
        _site_play_key(p): json.dumps(p, sort_keys=True)
        for p in head_doc
        if isinstance(p, dict)
    }
    if bmap == hmap:
        return
    base_guests = (base_cfg or {}).get("guests") or {}
    head_guests = (head_cfg or {}).get("guests") or {}
    for key in set(bmap) | set(hmap):
        if bmap.get(key) == hmap.get(key):
            continue
        p = next(
            (
                p
                for p in (head_doc if key in hmap else base_doc)
                if isinstance(p, dict) and _site_play_key(p) == key
            ),
            None,
        )
        if not p:
            scope["shared_all"] = True
            continue
        hosts = str(p.get("hosts") or "")
        if hosts == "all:!role_management":
            scope["shared_all"] = True
            scope["notes"].append("site.yml generic service play changed")
        elif (
            hosts.startswith("role_")
            and "/" not in hosts
            and "," not in hosts
            and ":" not in hosts
        ):
            role = hosts[len("role_") :]
            if role == "management":
                scope["manual_mgmt"] = True
            elif key in hmap:
                for name, guest in head_guests.items():
                    if (guest or {}).get("role") == role:
                        _add_existing_target(scope, base_guests, head_guests, name)
            else:
                # Removed play: be conservative.
                scope["shared_all"] = True
                scope["notes"].append(f"site.yml play removed: {key}")
        else:
            scope["shared_all"] = True
            scope["notes"].append(f"site.yml play with complex hosts changed: {hosts}")


def _parse_versions_text(text):
    versions = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        versions[key.strip().lower()] = value.strip().strip('"').strip("'")
    return versions


def _versions_roles(head, keys):
    """Map changed versions.lock keys to roles that reference them."""
    roles = set()
    for key in sorted(keys):
        proc = subprocess.run(
            ["git", "grep", "-l", "-F", key, head, "--", "ansible/roles"],
            cwd=str(REPO),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode not in (0, 1):
            raise RuntimeError(f"git grep failed for versions key {key}: {proc.stderr}")
        for line in proc.stdout.splitlines():
            path = line.split(":", 1)[1] if ":" in line else line
            parts = path.split("/")
            if len(parts) >= 3 and parts[0] == "ansible" and parts[1] == "roles":
                roles.add(parts[2])
    return roles


def compute_change_scope(base, head):
    """Classify changed files into Ansible targets and catalog effects.

    Specific role/catalog changes target only the affected guests; shared
    Ansible inputs fall back to all service guests. management is never part
    of site.yml and is reported as requiring a hand-run step.
    """
    scope = {
        "shared_all": False,
        "targets": set(),
        "manual_mgmt": False,
        "catalog_changed": False,
        "created_from_catalog": set(),
        "modified_from_catalog": set(),
        "removed_from_catalog": set(),
        "notes": [],
    }
    if not base:
        scope["shared_all"] = True
        scope["notes"].append("no recorded applied commit; running all service guests")
        return scope
    try:
        files = [
            line.strip()
            for line in run(["git", "diff", "--name-only", base, head]).splitlines()
            if line.strip()
        ]
    except Exception as exc:  # noqa: BLE001
        scope["shared_all"] = True
        scope["notes"].append(f"cannot diff {base}..{head}: {exc}")
        return scope

    roles = set()
    render_changed = False
    site_changed = False
    versions_changed = False
    for f in files:
        if f.endswith(".md") or f == "mise.toml":
            # Documentation and the developer task config are no-ops for guests
            # (mise.toml is bundled for mgmt but no mgmt tooling reads it).
            continue
        if f.startswith("ansible/roles/"):
            parts = f.split("/")
            if len(parts) >= 3:
                role = parts[2]
                if role == "management":
                    scope["manual_mgmt"] = True
                elif role == "base":
                    scope["shared_all"] = True
                else:
                    roles.add(role)
        elif f in SHARED_ANSIBLE_FILES:
            scope["shared_all"] = True
        elif f == "ansible/playbooks/site.yml":
            site_changed = True
        elif f.startswith("ansible/playbooks/"):
            # Only site.yml is reconciled; bootstrap/finalize are operator-run.
            continue
        elif f == "scripts/render_config.py":
            render_changed = True
        elif f == "versions.lock":
            versions_changed = True
        elif f == "mgmt/" or f.startswith("mgmt/"):
            # Management-guest setup bundle: installed by hand or bootstrap,
            # never by reconciliation.
            scope["manual_mgmt"] = True
        elif f == "config/homelab.yaml":
            scope["catalog_changed"] = True
        elif (
            f.startswith(
                (
                    "tofu/",
                    "scripts/",
                    "docs/",
                    "seed/",
                    "test/",
                    "tests/",
                    "patches/",
                    "applications/",
                    "LICENSES/",
                    "env/",
                    "bin/",
                )
            )
            or f in KNOWN_NO_ANSIBLE_FILES
        ):
            continue
        else:
            scope["shared_all"] = True

    if versions_changed:
        try:
            vb = _parse_versions_text(run(["git", "show", f"{base}:versions.lock"]))
            vh = _parse_versions_text(run(["git", "show", f"{head}:versions.lock"]))
            changed_keys = {
                key for key in set(vb) | set(vh) if vb.get(key) != vh.get(key)
            }
            version_roles = _versions_roles(head, changed_keys)
        except Exception as exc:  # noqa: BLE001
            scope["shared_all"] = True
            scope["notes"].append(f"versions.lock could not be compared: {exc}")
            version_roles = set()
        for role in version_roles:
            if role == "management":
                scope["manual_mgmt"] = True
            elif role == "base":
                scope["shared_all"] = True
            else:
                roles.add(role)

    base_cfg = head_cfg = None
    if (
        scope["catalog_changed"]
        or roles
        or scope["shared_all"]
        or render_changed
        or site_changed
    ):
        try:
            base_cfg = _config_at(base)
            head_cfg = _config_at(head)
        except Exception as exc:  # noqa: BLE001
            scope["shared_all"] = True
            scope["notes"].append(f"cannot parse config catalog: {exc}")
            return scope

    if head_cfg is not None:
        base_guests = (base_cfg or {}).get("guests") or {}
        head_guests = head_cfg.get("guests") or {}
        for name, guest in head_guests.items():
            if name not in base_guests:
                scope["created_from_catalog"].add(name)
            elif guest != base_guests[name]:
                scope["modified_from_catalog"].add(name)
        for name in base_guests:
            if name not in head_guests:
                scope["removed_from_catalog"].add(name)

        if scope["catalog_changed"]:
            for name in scope["created_from_catalog"] | scope["modified_from_catalog"]:
                if (head_guests.get(name) or {}).get("role") != "management":
                    scope["targets"].add(name)
            if (base_cfg or {}).get("http_services") != head_cfg.get("http_services"):
                for name, guest in head_guests.items():
                    if (guest or {}).get("role") == "caddy":
                        scope["targets"].add(name)
            if (base_cfg or {}).get("dns_records") != head_cfg.get("dns_records"):
                for name, guest in head_guests.items():
                    if (guest or {}).get("role") == "dns":
                        scope["targets"].add(name)
            for key in set((base_cfg or {}).keys()) | set(head_cfg.keys()):
                if key in ("guests", "http_services", "dns_records", "lab_domain"):
                    continue
                if (base_cfg or {}).get(key) != head_cfg.get(key):
                    scope["shared_all"] = True
                    scope["notes"].append(f"unknown catalog key changed: {key}")
            if (base_cfg or {}).get("lab_domain") != head_cfg.get("lab_domain"):
                scope["shared_all"] = True

        role_to_guests = {}
        for name, guest in head_guests.items():
            role = (guest or {}).get("role")
            if role and role != "management":
                role_to_guests.setdefault(role, set()).add(name)
        for role in roles:
            scope["targets"] |= role_to_guests.get(role, set())

        if scope["shared_all"]:
            scope["targets"] = {
                name
                for name, guest in head_guests.items()
                if (guest or {}).get("role") != "management"
            }
    elif scope["shared_all"]:
        scope["targets"] = None  # unknown catalog: let Ansible run its own plays

    if render_changed:
        _semantic_render_scope(base, head, scope, base_cfg, head_cfg)
    if site_changed:
        _semantic_site_scope(base, head, scope, base_cfg, head_cfg)

    return scope


def merge_scopes(first, second):
    """Merge two change scopes; target sets are unioned when scoped."""
    merged = {
        "shared_all": bool(first.get("shared_all") or second.get("shared_all")),
        "manual_mgmt": bool(first.get("manual_mgmt") or second.get("manual_mgmt")),
        "catalog_changed": bool(
            first.get("catalog_changed") or second.get("catalog_changed")
        ),
        "created_from_catalog": set(first.get("created_from_catalog") or set())
        | set(second.get("created_from_catalog") or set()),
        "modified_from_catalog": set(first.get("modified_from_catalog") or set())
        | set(second.get("modified_from_catalog") or set()),
        "removed_from_catalog": set(first.get("removed_from_catalog") or set())
        | set(second.get("removed_from_catalog") or set()),
        "notes": [],
        "targets": set(),
    }
    for note in list(first.get("notes") or []) + list(second.get("notes") or []):
        if note not in merged["notes"]:
            merged["notes"].append(note)
    t1 = first.get("targets")
    t2 = second.get("targets")
    if t1 is None or t2 is None:
        merged["targets"] = None
    else:
        merged["targets"] = set(t1) | set(t2)
    return merged


def change_summary(scope):
    return {
        "shared_all": bool(scope.get("shared_all")),
        "targets": sorted(scope["targets"])
        if scope.get("targets") is not None
        else "all",
        "manual_mgmt": bool(scope.get("manual_mgmt")),
        "created": sorted(scope.get("created_from_catalog") or []),
        "modified": sorted(scope.get("modified_from_catalog") or []),
        "removed": sorted(scope.get("removed_from_catalog") or []),
        "notes": list(scope.get("notes") or []),
    }


def write_health_status(commit, changed=False, changes=None, applied_commit=None):
    try:
        out = run(["/usr/bin/python3", "scripts/health_checks.py"], timeout=300)
        health = json.loads(out)
        healthy = all(v == "pass" for v in health.values() if isinstance(v, str))
        write_status(
            "healthy" if healthy else "degraded",
            step="health",
            commit=commit,
            changed=changed,
            changes=changes or [],
            applied_commit=applied_commit or commit,
            health=health,
        )
        return 0 if healthy else 1
    except Exception as exc:  # noqa: BLE001 - record any failure and keep running
        write_status(
            "error",
            step="health",
            commit=commit,
            applied_commit=applied_commit,
            changed=changed,
            changes=changes or [],
            message=str(exc),
        )
        return 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--once", action="store_true", help="run one reconciliation pass (timer mode)"
    )
    ap.add_argument(
        "--force-plan", action="store_true", help="run plan even when Git is unchanged"
    )
    args = ap.parse_args()

    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lockf = LOCK.open("w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another reconciliation run holds the lock; exiting")
        return 0

    try:
        applied = read_applied_commit()
        try:
            commit, changed = git_sync()
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error", step="git-fetch", applied_commit=applied, message=str(exc)
            )
            return 1

        # If git_sync checked out a commit that changes this script, re-exec it
        # so the candidate's own scoping logic is used before applying anything.
        if (
            changed
            and commit != applied
            and os.environ.get("HOMELAB_RECONCILE_REEXEC") != commit
        ):
            env = os.environ.copy()
            env["HOMELAB_RECONCILE_REEXEC"] = commit
            os.execve(
                sys.executable,
                [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]],
                env,
            )

        dirty = dirty_marker_exists()
        dirty_commit = read_dirty_commit() if dirty else None
        if dirty and not dirty_commit:
            write_status(
                "error",
                step="dirty",
                commit=commit,
                applied_commit=applied,
                message="dirty marker contains an invalid commit; refusing to guess scope",
            )
            return 1

        needs_apply = args.force_plan or commit != applied or dirty
        if not needs_apply:
            try:
                run(
                    [
                        "python3",
                        "scripts/render_config.py",
                        "--homelab",
                        "config/homelab.yaml",
                        "--site-env",
                        "site.env",
                        "--out",
                        "out/render",
                    ],
                    timeout=120,
                )
            except Exception as exc:  # noqa: BLE001
                write_status(
                    "error",
                    step="validate",
                    commit=commit,
                    applied_commit=applied,
                    message=str(exc),
                )
                return 1
            return write_health_status(
                commit, changed=False, changes=[], applied_commit=applied
            )

        write_status("running", step="validate", commit=commit, applied_commit=applied)
        try:
            run(
                [
                    "python3",
                    "scripts/render_config.py",
                    "--homelab",
                    "config/homelab.yaml",
                    "--site-env",
                    "site.env",
                    "--out",
                    "out/render",
                ],
                timeout=120,
            )
            run(["tofu", "-chdir=tofu", "validate", "-no-color"], timeout=300)
            run(
                [
                    "ansible-playbook",
                    "--syntax-check",
                    "-i",
                    "/srv/homelab/out/render/inventory/hosts.yml",
                    "playbooks/site.yml",
                ],
                cwd=REPO / "ansible",
                timeout=300,
            )
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="validate",
                commit=commit,
                applied_commit=applied,
                message=str(exc),
            )
            return 1

        write_status("running", step="plan", commit=commit, applied_commit=applied)
        planfile = Path("/var/lib/homelab/reconcile.tfplan")
        try:
            run(
                [
                    "tofu",
                    "-chdir=tofu",
                    "plan",
                    "-input=false",
                    "-no-color",
                    "-var-file=/srv/homelab/out/render/tofu.tfvars.json",
                    "-out",
                    str(planfile),
                ],
                timeout=600,
            )
            plan_json = run(
                ["tofu", "-chdir=tofu", "show", "-json", str(planfile)], timeout=300
            )
            actions, destructive = classify_plan(plan_json)
            guest_actions = plan_guest_actions(plan_json)
            scope = compute_change_scope(applied, commit)
            for item in guest_actions:
                if (
                    any(a in ("create", "update") for a in item["actions"])
                    and scope.get("targets") is not None
                ):
                    scope["targets"].add(item["name"])
            if dirty_commit:
                scope = merge_scopes(scope, compute_change_scope(applied, dirty_commit))
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="plan",
                commit=commit,
                applied_commit=applied,
                message=str(exc),
            )
            return 1

        approved_destructive = False
        approved_manual_mgmt = False
        if destructive:
            if has_approval("destructive", commit):
                approved_destructive = True
            else:
                write_status(
                    "needs_approval",
                    step="plan",
                    commit=commit,
                    applied_commit=applied,
                    destructive=destructive,
                    changes=actions,
                    scope=change_summary(scope),
                    message="destructive OpenTofu changes require explicit approval; nothing applied",
                )
                return 0

        if scope.get("manual_mgmt"):
            if has_approval("manual-mgmt", commit):
                approved_manual_mgmt = True
            else:
                write_status(
                    "needs_manual_mgmt",
                    step="ansible",
                    commit=commit,
                    applied_commit=applied,
                    changes=actions,
                    scope=change_summary(scope),
                    message="management role changes require the separate hand-run mgmt step; nothing applied",
                )
                return 0

        # Keep the last good applied commit as the scoping baseline and mark
        # the working state dirty before mutating anything. On failure the
        # marker forces a retry (and blocks a false healthy no-op); it is
        # cleared only after Tofu and Ansible both succeed.
        try:
            write_dirty_marker(commit)
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="dirty",
                commit=commit,
                applied_commit=applied,
                message=str(exc),
            )
            return 1

        if actions:
            write_status(
                "running",
                step="apply",
                commit=commit,
                applied_commit=applied,
                changes=actions,
                scope=change_summary(scope),
            )
            try:
                state_src = REPO / "tofu" / "terraform.tfstate"
                if state_src.exists():
                    backup = (
                        STATE_DIR
                        / "state-backups"
                        / (
                            "terraform.tfstate."
                            + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                        )
                    )
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    backup.write_bytes(state_src.read_bytes())
                    os.chmod(backup, 0o600)
                run(
                    [
                        "tofu",
                        "-chdir=tofu",
                        "apply",
                        "-input=false",
                        "-no-color",
                        "-auto-approve",
                        str(planfile),
                    ],
                    timeout=1800,
                )
            except Exception as exc:  # noqa: BLE001
                write_status(
                    "error",
                    step="apply",
                    commit=commit,
                    applied_commit=applied,
                    message=str(exc),
                )
                return 1

        targets = scope.get("targets")
        run_ansible = bool(scope.get("shared_all")) or bool(targets) or bool(actions)
        if run_ansible:
            write_status(
                "running",
                step="ansible",
                commit=commit,
                applied_commit=applied,
                changes=actions,
                scope=change_summary(scope),
            )
            cmd = [
                "ansible-playbook",
                "-i",
                "/srv/homelab/out/render/inventory/hosts.yml",
                "playbooks/site.yml",
            ]
            if not scope.get("shared_all") and targets:
                cmd += ["--limit", ",".join(sorted(targets))]
            try:
                run(cmd, cwd=REPO / "ansible", timeout=3600)
            except Exception as exc:  # noqa: BLE001
                write_status(
                    "error",
                    step="ansible",
                    commit=commit,
                    applied_commit=applied,
                    message=str(exc),
                )
                return 1

        if approved_destructive:
            consume_approval("destructive", commit)
        if approved_manual_mgmt:
            consume_approval("manual-mgmt", commit)
        try:
            write_applied_commit(commit)
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="record-applied",
                commit=commit,
                applied_commit=applied,
                message=str(exc),
            )
            return 1
        try:
            clear_dirty_marker()
        except Exception as exc:  # noqa: BLE001
            write_status(
                "error",
                step="dirty",
                commit=commit,
                applied_commit=commit,
                message=str(exc),
            )
            return 1

        write_status(
            "running",
            step="health",
            commit=commit,
            applied_commit=commit,
            changes=actions,
            scope=change_summary(scope),
        )
        return write_health_status(
            commit,
            changed=changed,
            changes=actions,
            applied_commit=commit,
        )
    finally:
        try:
            fcntl.flock(lockf, fcntl.LOCK_UN)
        finally:
            lockf.close()


if __name__ == "__main__":
    sys.exit(main())
