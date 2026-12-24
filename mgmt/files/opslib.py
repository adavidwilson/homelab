"""Shared low-level helpers for repo scripts and root-owned management tools."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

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
APPROVAL_KINDS = ("manual-mgmt", "destructive")
TIMERS = ("homelab-reconcile.timer", "homelab-github-sync.timer")
SITE_DEFAULTS = {
    "SITE_HOSTNAME": "atlas",
    "SITE_TIMEZONE": "America/New_York",
    "LAB_DOMAIN": "lab.example.com",
    "UPDATE_SERVER_URL": "http://10.10.0.3:8080/os",
    "UPDATE_CHANNEL": "custom",
    "CADDY_ACME_MODE": "staging",
}


def parse_env_text(text: str, *, lower: bool = False) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        values[key.lower() if lower else key] = value.strip().strip('"').strip("'")
    return values


def read_env_file(path, *, lower: bool = False) -> dict[str, str]:
    try:
        text = Path(path).read_text()
    except OSError:
        return {}
    return parse_env_text(text, lower=lower)


def sha256_file(path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def approval_path(state_dir, kind, commit, sha_re, *, invalid_is_none=False):
    if kind not in APPROVAL_KINDS:
        raise ValueError(f"unknown approval kind: {kind}")
    if not sha_re.match(commit or ""):
        if invalid_is_none:
            return None
        raise ValueError(f"invalid commit: {commit!r}")
    return Path(state_dir) / "approvals" / kind / f"{commit}.approved"


def read_sha_file(path, sha_re):
    try:
        value = Path(path).read_text().strip()
    except OSError:
        return None
    return value if sha_re.match(value) else None


def write_sha_file(path, commit, sha_re, error_prefix):
    if not sha_re.match(commit or ""):
        raise RuntimeError(f"{error_prefix}: {commit!r}")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(commit + "\n")
    os.chmod(tmp, 0o644)
    tmp.replace(path)


def clear_file(path):
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass


def render_commit_outputs(commit, repo):
    tmp = Path(tempfile.mkdtemp(prefix="scope-render-"))
    try:
        archive = subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(repo),
                "archive",
                commit,
            ],
            check=False,
            capture_output=True,
        )
        if archive.returncode != 0:
            raise RuntimeError(
                f"git archive failed for {commit}: "
                f"{archive.stderr.decode(errors='replace')[-1000:]}"
            )
        subprocess.run(
            ["tar", "-x", "-C", str(tmp)],
            input=archive.stdout,
            check=True,
            capture_output=True,
        )
        site_env = Path(repo) / "site.env"
        if not site_env.exists():
            raise RuntimeError("mgmt site.env is missing")
        shutil.copy2(site_env, tmp / "site.env")
        proc = subprocess.run(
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
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"render_config failed for {commit}:\n"
                f"{(proc.stdout or '')[-1500:]}\n{(proc.stderr or '')[-1500:]}"
            )
        import yaml

        gv = (
            yaml.safe_load(
                (tmp / "out" / "inventory" / "group_vars" / "all.yml").read_text()
            )
            or {}
        )
        inv = (
            yaml.safe_load((tmp / "out" / "inventory" / "hosts.yml").read_text()) or {}
        )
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


def _semantic_render_scope(
    base, head, scope, base_cfg, head_cfg, *, render_outputs, grep_key
):
    try:
        gb, ib = render_outputs(base)
        gh, ih = render_outputs(head)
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
        if not grep_key(head, key):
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


def _semantic_site_scope(
    base, head, scope, base_cfg, head_cfg, *, show_file, load_yaml
):
    try:
        base_doc = [
            x for x in (load_yaml(show_file(base, "ansible/playbooks/site.yml")) or [])
        ]
        head_doc = [
            x for x in (load_yaml(show_file(head, "ansible/playbooks/site.yml")) or [])
        ]
    except Exception as exc:  # noqa: BLE001
        scope["shared_all"] = True
        scope["notes"].append(f"site.yml could not be compared: {exc}")
        return
    bmap = {_site_play_key(p): _json_dumps(p) for p in base_doc if isinstance(p, dict)}
    hmap = {_site_play_key(p): _json_dumps(p) for p in head_doc if isinstance(p, dict)}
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
                scope["shared_all"] = True
                scope["notes"].append(f"site.yml play removed: {key}")
        else:
            scope["shared_all"] = True
            scope["notes"].append(f"site.yml play with complex hosts changed: {hosts}")


def _json_dumps(value):
    import json

    return json.dumps(value, sort_keys=True)


def _versions_roles_from_grep(head, keys, grep_files):
    roles = set()
    for key in sorted(keys):
        proc = grep_files(head, key)
        if proc.returncode not in (0, 1):
            raise RuntimeError(f"git grep failed for versions key {key}: {proc.stderr}")
        for line in (proc.stdout or "").splitlines():
            path = line.split(":", 1)[1] if ":" in line else line
            parts = path.split("/")
            if len(parts) >= 3 and parts[0] == "ansible" and parts[1] == "roles":
                roles.add(parts[2])
    return roles


def compute_scope(
    base,
    head,
    *,
    diff_files,
    config_at,
    render_outputs,
    show_file,
    grep_key,
    grep_files,
    load_yaml,
    unknown_targets_none=False,
):
    scope = {
        "files": [],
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
        files = [line.strip() for line in diff_files(base, head) if line.strip()]
    except Exception as exc:  # noqa: BLE001
        scope["shared_all"] = True
        scope["notes"].append(f"cannot diff {base}..{head}: {exc}")
        return scope
    scope["files"] = files
    roles = set()
    render_changed = False
    site_changed = False
    versions_changed = False
    for f in files:
        if f.endswith(".md") or f == "mise.toml":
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
            continue
        elif f == "scripts/render_config.py":
            render_changed = True
        elif f == "versions.lock":
            versions_changed = True
        elif f == "mgmt/" or f.startswith("mgmt/"):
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
            vb = parse_env_text(show_file(base, "versions.lock"), lower=True)
            vh = parse_env_text(show_file(head, "versions.lock"), lower=True)
            changed_keys = {k for k in set(vb) | set(vh) if vb.get(k) != vh.get(k)}
            version_roles = _versions_roles_from_grep(head, changed_keys, grep_files)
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
            base_cfg = config_at(base)
            head_cfg = config_at(head)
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
    elif scope["shared_all"] and unknown_targets_none:
        scope["targets"] = None
    if render_changed:
        _semantic_render_scope(
            base,
            head,
            scope,
            base_cfg,
            head_cfg,
            render_outputs=render_outputs,
            grep_key=grep_key,
        )
    if site_changed:
        _semantic_site_scope(
            base,
            head,
            scope,
            base_cfg,
            head_cfg,
            show_file=show_file,
            load_yaml=load_yaml,
        )
    return scope
