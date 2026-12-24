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

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
import opslib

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

KNOWN_NO_ANSIBLE_FILES = opslib.KNOWN_NO_ANSIBLE_FILES
SHARED_ANSIBLE_FILES = opslib.SHARED_ANSIBLE_FILES
TIMERS = opslib.TIMERS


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


def systemctl(*args, runner=None):
    return (runner or run)(["systemctl"] + list(args), check=False)


clear_file = opslib.clear_file


def sha256_file(path):
    return opslib.sha256_file(path)


def sha256_bytes(data):
    return opslib.sha256_bytes(data)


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
    return opslib.read_sha_file(APPLIED, SHA_RE)


def write_applied_commit(commit):
    opslib.write_sha_file(APPLIED, commit, SHA_RE, "invalid commit")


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
    return opslib.render_commit_outputs(commit, REPO)


def _load_yaml_text(text):
    import yaml

    return yaml.safe_load(text) or {}


def analyze_change(base, head):
    """Return catalog/role effects for base..head without executing anything."""
    scope = opslib.compute_scope(
        base,
        head,
        diff_files=lambda b, h: [
            line.strip()
            for line in git(["diff", "--name-only", b, h]).stdout.splitlines()
            if line.strip()
        ],
        config_at=load_config_at,
        render_outputs=_render_commit_outputs,
        show_file=lambda commit, path: git(["show", f"{commit}:{path}"]).stdout,
        grep_key=lambda commit, key: (
            git(
                [
                    "grep",
                    "-q",
                    "-F",
                    key,
                    commit,
                    "--",
                    "ansible/roles",
                    "ansible/playbooks",
                ],
                check=False,
            ).returncode
            == 0
        ),
        grep_files=lambda commit, key: git(
            ["grep", "-l", "-F", key, commit, "--", "ansible/roles"], check=False
        ),
        load_yaml=_load_yaml_text,
        unknown_targets_none=False,
    )
    return {
        "files": scope["files"],
        "shared_all": scope["shared_all"],
        "targets": scope["targets"],
        "created": scope["created_from_catalog"],
        "modified": scope["modified_from_catalog"],
        "removed": scope["removed_from_catalog"],
        "manual_mgmt": scope["manual_mgmt"],
        "notes": scope["notes"],
    }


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
