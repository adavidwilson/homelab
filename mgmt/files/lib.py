"""Shared helpers for root-owned homelab management operations."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path("/srv/homelab")
BARE = Path("/srv/git/homelab.git")
DEPLOY_USER = "deploy"
STATE = Path("/var/lib/homelab")
CHANGES = STATE / "changes"
APPLIED = STATE / "applied-commit"
BASELINE = STATE / "baseline.json"
STATUS = STATE / "reconcile-status.json"
LOCK = STATE / "reconcile.lock"
OPS_LOG = STATE / "ops.log"
GITHUB_URL = "https://github.com/adavidwilson/homelab.git"
PROTECTED = {"mgmt", "hermes"}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
GUEST_ADDR_RE = re.compile(r'^incus_instance\.guest\["([^"]+)"\]$')

KNOWN_NO_ANSIBLE_FILES = {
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
    STATE.mkdir(parents=True, exist_ok=True)
    line = time.strftime("[%Y-%m-%dT%H:%M:%SZ] ", time.gmtime()) + msg
    try:
        with OPS_LOG.open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, file=sys.stderr, flush=True)


def run(cmd, cwd=None, timeout=1800, check=True, input_text=None):
    p = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        check=False,
        text=True,
        capture_output=True,
        input=input_text,
        timeout=timeout,
    )
    if check and p.returncode != 0:
        raise RuntimeError(
            f"command failed ({p.returncode}): {' '.join(cmd)}\n"
            f"{(p.stdout or '')[-2000:]}\n{(p.stderr or '')[-2000:]}"
        )
    return p


def run_bytes(cmd, timeout=1800, input_bytes=None):
    p = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        input=input_bytes,
        timeout=timeout,
    )
    if p.returncode != 0:
        raise RuntimeError(
            f"command failed ({p.returncode}): {' '.join(cmd)}\n"
            f"{p.stderr[-2000:].decode(errors='replace')}"
        )
    return p.stdout


def bare_git(args, check=True):
    return run(
        [
            "sudo",
            "-u",
            DEPLOY_USER,
            "--",
            "env",
            "HOME=/home/deploy",
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            f"safe.directory={BARE}",
            "-C",
            str(BARE),
        ]
        + list(args),
        check=check,
    )


def git(args, cwd=REPO, check=True):
    if Path(cwd) == Path(BARE):
        return bare_git(args, check=check)
    return run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(cwd)] + list(args),
        check=check,
    )


def git_out(args, cwd=REPO):
    return git(args, cwd=cwd).stdout.strip()


def sha256_file(path):
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data):
    import hashlib

    return hashlib.sha256(data).hexdigest()


def atomic_write_text(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    tmp.replace(path)


def atomic_write_json(path, data, mode=0o600):
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n", mode)


def read_applied_commit():
    try:
        value = APPLIED.read_text().strip()
    except OSError:
        return None
    return value if SHA_RE.match(value) else None


def write_applied_commit(commit):
    if not SHA_RE.match(commit or ""):
        raise RuntimeError(f"invalid commit: {commit!r}")
    atomic_write_text(APPLIED, commit + "\n", mode=0o644)


def load_config_at(commit):
    import yaml

    text = git(["show", f"{commit}:config/homelab.yaml"]).stdout
    return yaml.safe_load(text) or {}


def deployed_guests(cfg):
    return {
        name: (guest or {})
        for name, guest in (cfg.get("guests") or {}).items()
        if (guest or {}).get("role") != "management"
    }


def _render_commit_outputs(commit):
    import yaml

    tmp = Path(tempfile.mkdtemp(prefix="scope-render-"))
    try:
        archive = run_bytes(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(REPO),
                "archive",
                commit,
            ]
        )
        run_bytes(["tar", "-x", "-C", str(tmp)], input_bytes=archive)
        site_env = REPO / "site.env"
        if not site_env.exists():
            raise RuntimeError("mgmt site.env is missing")
        shutil.copy2(site_env, tmp / "site.env")
        run(
            [
                "/usr/bin/python3",
                str(tmp / "scripts" / "render_config.py"),
                "--homelab",
                str(tmp / "config" / "homelab.yaml"),
                "--site-env",
                str(tmp / "site.env"),
                "--out",
                str(tmp / "out"),
            ],
            timeout=120,
        )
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


def _add_existing_target(result, base_guests, head_guests, name):
    if (
        name in head_guests
        and (head_guests.get(name) or {}).get("role") != "management"
    ):
        result["targets"].add(name)
        if name in base_guests:
            result["modified"].add(name)


def _semantic_render_scope(base, head, result, base_cfg, head_cfg):
    try:
        gb, ib = _render_commit_outputs(base)
        gh, ih = _render_commit_outputs(head)
    except Exception as exc:  # noqa: BLE001
        result["shared_all"] = True
        result["notes"].append(f"render_config change could not be compared: {exc}")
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
            result["shared_all"] = True
            result["notes"].append(f"rendered global config changed: {key}")
            return
    for key in set(gb) - set(gh):
        if key in per_guest_keys:
            continue
        # Ignore a retired key only when nothing in the candidate tree still
        # references it; otherwise existing guests may be affected.
        ref = git(
            ["grep", "-q", "-F", key, head, "--", "ansible/roles", "ansible/playbooks"],
            check=False,
        )
        if ref.returncode != 0:
            continue
        result["shared_all"] = True
        result["notes"].append(f"rendered global config key removed: {key}")
        return
    fb = gb.get("guest_firewall") or {}
    fh = gh.get("guest_firewall") or {}
    for name in set(fb) | set(fh):
        if fb.get(name) != fh.get(name):
            _add_existing_target(result, base_guests, head_guests, name)
    for key in ("guest_ips", "guest_roles"):
        b = gb.get(key) or {}
        h = gh.get(key) or {}
        for name in set(b) | set(h):
            if b.get(name) != h.get(name):
                _add_existing_target(result, base_guests, head_guests, name)
    if gb.get("http_services") != gh.get("http_services"):
        for name, guest in head_guests.items():
            if (guest or {}).get("role") == "caddy":
                _add_existing_target(result, base_guests, head_guests, name)
    if gb.get("dns_records") != gh.get("dns_records"):
        for name, guest in head_guests.items():
            if (guest or {}).get("role") == "dns":
                _add_existing_target(result, base_guests, head_guests, name)
    bh = (ib.get("all") or {}).get("hosts") or {}
    hh = (ih.get("all") or {}).get("hosts") or {}
    for name in set(bh) | set(hh):
        if bh.get(name) != hh.get(name):
            _add_existing_target(result, base_guests, head_guests, name)
    bg = (ib.get("all") or {}).get("children") or {}
    hg = (ih.get("all") or {}).get("children") or {}
    for group in set(bg) | set(hg):
        if bg.get(group) != hg.get(group):
            if group.startswith("role_"):
                role = group[len("role_") :]
                if role == "management":
                    result["manual_mgmt"] = True
                else:
                    for name, guest in head_guests.items():
                        if (guest or {}).get("role") == role:
                            _add_existing_target(result, base_guests, head_guests, name)
            else:
                result["shared_all"] = True
                result["notes"].append(f"rendered inventory group changed: {group}")
                return


def _site_play_key(play):
    return (str(play.get("name") or ""), str(play.get("hosts") or ""))


def _semantic_site_scope(base, head, result, base_cfg, head_cfg):
    import yaml

    try:
        base_doc = (
            yaml.safe_load(git(["show", f"{base}:ansible/playbooks/site.yml"]).stdout)
            or []
        )
        head_doc = (
            yaml.safe_load(git(["show", f"{head}:ansible/playbooks/site.yml"]).stdout)
            or []
        )
    except Exception as exc:  # noqa: BLE001
        result["shared_all"] = True
        result["notes"].append(f"site.yml could not be compared: {exc}")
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
            result["shared_all"] = True
            continue
        hosts = str(p.get("hosts") or "")
        if hosts == "all:!role_management":
            result["shared_all"] = True
            result["notes"].append("site.yml generic service play changed")
        elif (
            hosts.startswith("role_")
            and "/" not in hosts
            and "," not in hosts
            and ":" not in hosts
        ):
            role = hosts[len("role_") :]
            if role == "management":
                result["manual_mgmt"] = True
            elif key in hmap:
                for name, guest in head_guests.items():
                    if (guest or {}).get("role") == role:
                        _add_existing_target(result, base_guests, head_guests, name)
            else:
                result["shared_all"] = True
                result["notes"].append(f"site.yml play removed: {key}")
        else:
            result["shared_all"] = True
            result["notes"].append(f"site.yml play with complex hosts changed: {hosts}")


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
    roles = set()
    for key in sorted(keys):
        proc = git(["grep", "-l", "-F", key, head, "--", "ansible/roles"], check=False)
        if proc.returncode not in (0, 1):
            raise RuntimeError(f"git grep failed for versions key {key}: {proc.stderr}")
        for line in proc.stdout.splitlines():
            path = line.split(":", 1)[1] if ":" in line else line
            parts = path.split("/")
            if len(parts) >= 3 and parts[0] == "ansible" and parts[1] == "roles":
                roles.add(parts[2])
    return roles


def analyze_change(base, head):
    """Return catalog/role effects for base..head without executing anything."""
    result = {
        "files": [],
        "shared_all": False,
        "targets": set(),
        "created": set(),
        "modified": set(),
        "removed": set(),
        "manual_mgmt": False,
        "notes": [],
    }
    files = [
        line.strip()
        for line in git(["diff", "--name-only", base, head]).stdout.splitlines()
        if line.strip()
    ]
    result["files"] = files
    roles = set()
    catalog_changed = False
    render_changed = False
    site_changed = False
    versions_changed = False
    for f in files:
        if f.startswith("ansible/roles/"):
            parts = f.split("/")
            if len(parts) >= 3:
                role = parts[2]
                if role == "management":
                    result["manual_mgmt"] = True
                elif role == "base":
                    result["shared_all"] = True
                else:
                    roles.add(role)
        elif f in SHARED_ANSIBLE_FILES:
            result["shared_all"] = True
        elif f == "ansible/playbooks/site.yml":
            site_changed = True
        elif f.startswith("ansible/playbooks/"):
            continue
        elif f == "scripts/render_config.py":
            render_changed = True
        elif f == "versions.lock":
            versions_changed = True
        elif f == "config/homelab.yaml":
            catalog_changed = True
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
                )
            )
            or f in KNOWN_NO_ANSIBLE_FILES
        ):
            continue
        else:
            result["shared_all"] = True

    if versions_changed:
        try:
            vb = _parse_versions_text(git(["show", f"{base}:versions.lock"]).stdout)
            vh = _parse_versions_text(git(["show", f"{head}:versions.lock"]).stdout)
            changed_keys = {
                key for key in set(vb) | set(vh) if vb.get(key) != vh.get(key)
            }
            version_roles = _versions_roles(head, changed_keys)
        except Exception as exc:  # noqa: BLE001
            result["shared_all"] = True
            result["notes"].append(f"versions.lock could not be compared: {exc}")
            version_roles = set()
        for role in version_roles:
            if role == "management":
                result["manual_mgmt"] = True
            elif role == "base":
                result["shared_all"] = True
            else:
                roles.add(role)

    base_cfg = head_cfg = None
    if (
        catalog_changed
        or roles
        or result["shared_all"]
        or render_changed
        or site_changed
    ):
        try:
            base_cfg = load_config_at(base)
            head_cfg = load_config_at(head)
        except Exception as exc:  # noqa: BLE001
            result["shared_all"] = True
            result["notes"].append(f"cannot parse config catalog: {exc}")
            return result

    if head_cfg is not None:
        base_guests = (base_cfg or {}).get("guests") or {}
        head_guests = head_cfg.get("guests") or {}
        for name, guest in head_guests.items():
            if name not in base_guests:
                result["created"].add(name)
            elif guest != base_guests[name]:
                result["modified"].add(name)
        for name in base_guests:
            if name not in head_guests:
                result["removed"].add(name)
        if catalog_changed:
            for name in result["created"] | result["modified"]:
                if (head_guests.get(name) or {}).get("role") != "management":
                    result["targets"].add(name)
            if (base_cfg or {}).get("http_services") != head_cfg.get("http_services"):
                for name, guest in head_guests.items():
                    if (guest or {}).get("role") == "caddy":
                        result["targets"].add(name)
            if (base_cfg or {}).get("dns_records") != head_cfg.get("dns_records"):
                for name, guest in head_guests.items():
                    if (guest or {}).get("role") == "dns":
                        result["targets"].add(name)
            for key in set((base_cfg or {}).keys()) | set(head_cfg.keys()):
                if key in ("guests", "http_services", "dns_records", "lab_domain"):
                    continue
                if (base_cfg or {}).get(key) != head_cfg.get(key):
                    result["shared_all"] = True
                    result["notes"].append(f"unknown catalog key changed: {key}")
            if (base_cfg or {}).get("lab_domain") != head_cfg.get("lab_domain"):
                result["shared_all"] = True
        role_to_guests = {}
        for name, guest in head_guests.items():
            role = (guest or {}).get("role")
            if role and role != "management":
                role_to_guests.setdefault(role, set()).add(name)
        for role in roles:
            result["targets"] |= role_to_guests.get(role, set())
        if result["shared_all"]:
            result["targets"] = {
                name
                for name, guest in head_guests.items()
                if (guest or {}).get("role") != "management"
            }
    if render_changed:
        _semantic_render_scope(base, head, result, base_cfg, head_cfg)
    if site_changed:
        _semantic_site_scope(base, head, result, base_cfg, head_cfg)
    return result


def state_guest_names(state_path):
    data = json.loads(Path(state_path).read_text())
    names = set()
    for res in data.get("resources", []) or []:
        if res.get("type") == "incus_instance" and res.get("name") == "guest":
            for inst in res.get("instances", []) or []:
                key = inst.get("index_key")
                if key is not None:
                    names.add(str(key))
    return names


def parse_plan_actions(plan_json):
    plan = json.loads(plan_json)
    guests = {}
    other = []
    for rc in plan.get("resource_changes", []) or []:
        acts = (rc.get("change") or {}).get("actions") or []
        if acts == ["no-op"] or not acts:
            continue
        addr = rc.get("address") or ""
        m = GUEST_ADDR_RE.match(addr)
        if m:
            guests[m.group(1)] = acts
        else:
            other.append({"address": addr, "actions": acts})
    return guests, other


def plan_commit(commit, state_path=None):
    """Run an isolated OpenTofu plan for commit against the given state copy."""
    state_path = Path(state_path or (REPO / "tofu" / "terraform.tfstate"))
    if not state_path.exists():
        raise RuntimeError(f"OpenTofu state missing: {state_path}")
    (STATE / "tmp").mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="plan-", dir=str(STATE / "tmp")))
    try:
        archive = run_bytes(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(REPO),
                "archive",
                commit,
            ]
        )
        run_bytes(["tar", "-x", "-C", str(tmp)], input_bytes=archive)
        site_env = REPO / "site.env"
        if not site_env.exists():
            raise RuntimeError("mgmt site.env is missing")
        shutil.copy2(site_env, tmp / "site.env")
        os.chmod(tmp / "site.env", 0o600)
        run(
            [
                "/usr/bin/python3",
                str(tmp / "scripts" / "render_config.py"),
                "--homelab",
                str(tmp / "config" / "homelab.yaml"),
                "--site-env",
                str(tmp / "site.env"),
                "--out",
                str(tmp / "out" / "render"),
            ],
            timeout=120,
        )
        src_tofu = REPO / "tofu"
        dst_tofu = tmp / "tofu"
        if (src_tofu / ".terraform").is_dir():
            shutil.copytree(src_tofu / ".terraform", dst_tofu / ".terraform")
        lock = src_tofu / ".terraform.lock.hcl"
        if lock.exists():
            shutil.copy2(lock, dst_tofu / ".terraform.lock.hcl")
            os.chmod(dst_tofu / ".terraform.lock.hcl", 0o600)
        shutil.copy2(state_path, dst_tofu / "terraform.tfstate")
        os.chmod(dst_tofu / "terraform.tfstate", 0o600)
        run(
            ["tofu", "-chdir", str(dst_tofu), "init", "-input=false", "-no-color"],
            timeout=300,
        )
        planfile = tmp / "plan.tfplan"
        p = run(
            [
                "tofu",
                "-chdir",
                str(dst_tofu),
                "plan",
                "-input=false",
                "-no-color",
                "-var-file",
                str(tmp / "out" / "render" / "tofu.tfvars.json"),
                "-out",
                str(planfile),
            ],
            timeout=600,
            check=False,
        )
        if p.returncode != 0:
            raise RuntimeError(
                f"tofu plan failed for {commit}:\n{(p.stdout or '')[-3000:]}\n{(p.stderr or '')[-2000:]}"
            )
        show = run(
            ["tofu", "-chdir", str(dst_tofu), "show", "-json", str(planfile)],
            timeout=300,
        ).stdout
        guests, other = parse_plan_actions(show)
        return {"guests": guests, "other": other}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def incus(args, check=True, timeout=600, input_bytes=None):
    cmd = ["incus"] + list(args)
    if input_bytes is not None:
        return run_bytes(cmd, timeout=timeout, input_bytes=input_bytes)
    return run(cmd, timeout=timeout, check=check)


def incus_guests():
    out = incus(["list", "--format", "csv", "-c", "ns"], check=True).stdout
    return {
        row.split(",")[0]: row.split(",")[1] for row in out.splitlines() if "," in row
    }


def incus_exists(name):
    return incus(["info", name], check=False).returncode == 0


def incus_config_get(name, key):
    p = incus(["config", "get", name, key], check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def wait_guest_ready(name, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if incus(["exec", "-T", name, "--", "true"], check=False).returncode == 0:
            return
        time.sleep(2)
    raise RuntimeError(f"guest {name} did not become exec-ready in {timeout}s")


def wait_systemd_ready(name, timeout=180):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        p = incus(
            ["exec", "-T", name, "--", "systemctl", "is-system-running"],
            check=False,
            timeout=30,
        )
        last = (p.stdout or p.stderr or "").strip()
        if last in ("running", "degraded"):
            return
        time.sleep(2)
    raise RuntimeError(
        f"systemd did not become ready in {name} within {timeout}s (last={last!r})"
    )


def guest_caddy_tree_hash(guest="caddy"):
    cmd = [
        "incus",
        "exec",
        "-T",
        guest,
        "--",
        "sh",
        "-c",
        "cd /var/lib/caddy && find . -type f -print0 | sort -z | xargs -0 -r sha256sum | sha256sum",
    ]
    out = run(cmd, timeout=120).stdout.strip()
    return out.split()[0] if out else ""


def caddy_tar_bytes():
    return run_bytes(
        [
            "incus",
            "exec",
            "-T",
            "caddy",
            "--",
            "tar",
            "--warning=no-file-changed",
            "-C",
            "/var/lib",
            "-cf",
            "-",
            "caddy",
        ],
        timeout=600,
    )


def caddy_certs_from_tar(tar_bytes):
    import hashlib
    import io
    import tarfile

    certs = []
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tar:
        for member in tar.getmembers():
            if not member.isfile() or not member.name.endswith(".crt"):
                continue
            if "/certificates/" not in member.name and not member.name.endswith(
                "/certificates"
            ):
                # Caddy stores certs below certificates/; keep any .crt anyway.
                pass
            data = tar.extractfile(member).read()
            info = {
                "path": member.name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
            p = subprocess.run(
                [
                    "openssl",
                    "x509",
                    "-noout",
                    "-subject",
                    "-issuer",
                    "-fingerprint",
                    "-sha256",
                    "-dates",
                ],
                input=data,
                capture_output=True,
                check=False,
            )
            if p.returncode == 0:
                info["x509"] = p.stdout.decode(errors="replace").strip().splitlines()
            certs.append(info)
    return certs
