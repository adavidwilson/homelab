#!/usr/bin/env python3
"""Encrypted incremental disaster-recovery backups for Atlas.

Runs as root inside the management guest. Each run creates restic snapshots
for every catalog guest (streamed directly from `incus export`), custom storage
volumes, and a platform bundle carrying host/tooling state. Targets are
configured separately (see /etc/homelab/backup/targets) and may be SFTP, S3, or
a local directory. A configured primary target receives the backup; mirror
targets receive a `restic copy` after the primary run completes.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import json
import os
import pwd
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import restic_target as rt

REPO = Path("/srv/homelab")
BARE = Path("/srv/git/homelab.git")
STATE = Path("/var/lib/homelab")
STATUS = STATE / "backup-status.json"
LOG = STATE / "backup.log"
LOCK = STATE / "reconcile.lock"
SITE_ENV = REPO / "site.env"
BACKUP_ENV = Path("/etc/homelab/backup.env")
BACKUP_HOME = Path("/etc/homelab/backup")
TARGETS_DIR = BACKUP_HOME / "targets"
CATALOG = REPO / "config" / "homelab.yaml"
TOFU_DIR = REPO / "tofu"
TOFU_STATE = TOFU_DIR / "terraform.tfstate"
TOFU_LOCK = TOFU_DIR / ".terraform.lock.hcl"
SECRETS = REPO / "secrets"
INCUS_CONF_DIR = Path("/root/.config/incus")
TIMERS = ("homelab-reconcile.timer", "homelab-github-sync.timer")
TAG = "atlas-dr"
FORMAT = "atlas-dr/2"
ROLE_START_RANK = {
    "dns": 0,
    "caddy": 1,
    "management": 2,
    "update_server": 3,
    "monitoring": 4,
    "example": 5,
    "hermes": 6,
}
DEFAULT_POLICY = {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12}
PROGRESS_INTERVAL = 30


class BackupError(RuntimeError):
    pass


def now_utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def log(msg):
    line = f"[{now_utc()}] {msg}"
    print(line, file=sys.stderr, flush=True)
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def parse_env_text(text):
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def read_env_file(path):
    try:
        return parse_env_text(Path(path).read_text())
    except OSError:
        return {}


def _int_setting(mapping, key, default):
    value = mapping.get(key, "")
    if value in (None, ""):
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise BackupError(f"invalid integer setting {key}={value!r}") from exc


def load_policy():
    env = read_env_file(BACKUP_ENV)
    env.update(read_env_file(SITE_ENV))
    for key in (
        "BACKUP_KEEP_DAILY",
        "BACKUP_KEEP_WEEKLY",
        "BACKUP_KEEP_MONTHLY",
    ):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return {
        "keep_daily": _int_setting(env, "BACKUP_KEEP_DAILY", 7),
        "keep_weekly": _int_setting(env, "BACKUP_KEEP_WEEKLY", 4),
        "keep_monthly": _int_setting(env, "BACKUP_KEEP_MONTHLY", 12),
    }


def write_status(status):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = STATUS.with_name(STATUS.name + ".tmp")
        tmp.write_text(json.dumps(status, indent=2, sort_keys=True) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(STATUS)
    except OSError as exc:
        log(f"could not write backup status: {exc}")


def run(cmd, timeout=600, check=True, input_text=None):
    try:
        p = subprocess.run(
            [str(c) for c in cmd],
            check=False,
            text=True,
            capture_output=True,
            input=input_text,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise BackupError(
            f"command timed out after {timeout}s: {' '.join(cmd)}"
        ) from exc
    if check and p.returncode != 0:
        raise BackupError(
            f"command failed ({p.returncode}): {' '.join(cmd)}\n"
            f"{(p.stdout or '')[-2000:]}\n{(p.stderr or '')[-2000:]}"
        )
    return p


def run_bytes(cmd, timeout=600, input_bytes=None, check=True):
    try:
        p = subprocess.run(
            [str(c) for c in cmd],
            check=False,
            text=False,
            capture_output=True,
            input=input_bytes,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise BackupError(
            f"command timed out after {timeout}s: {' '.join(cmd)}"
        ) from exc
    if check and p.returncode != 0:
        raise BackupError(
            f"command failed ({p.returncode}): {' '.join(cmd)}\n"
            f"{(p.stderr or b'').decode(errors='replace')[-2000:]}"
        )
    return p.stdout


def incus(args, timeout=600, check=True):
    return run(["incus"] + list(args), timeout=timeout, check=check)


def incus_guests():
    p = incus(["list", "--format", "csv", "-c", "n,s"], timeout=120)
    guests = {}
    for line in p.stdout.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 2 and parts[0]:
            guests[parts[0]] = parts[1]
    return guests


def incus_guest_state(name):
    p = incus(["list", name, "--format", "csv", "-c", "s"], timeout=60, check=False)
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def systemctl(*args):
    return run(["systemctl"] + list(args), timeout=60, check=False)


def pause_timers():
    active = []
    for timer in TIMERS:
        if systemctl("cat", timer).returncode != 0:
            continue
        if systemctl("is-active", timer).stdout.strip() == "active":
            systemctl("stop", timer)
            active.append(timer)
    return active


def restore_timers(active):
    for timer in active:
        systemctl("start", timer)


def wait_guest_running(name, timeout=300, ready=True):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        last = incus_guest_state(name) or ""
        if last == "RUNNING":
            if not ready:
                return
            probe = incus(["exec", "-T", name, "--", "true"], timeout=30, check=False)
            if probe.returncode == 0:
                return
        time.sleep(2)
    raise BackupError(
        f"guest {name} did not become ready within {timeout}s (state={last!r})"
    )


def stop_guest(name, timeout=180):
    state = incus_guest_state(name)
    if state == "STOPPED":
        return False
    if state is None:
        raise BackupError(f"guest {name} does not exist")
    p = incus(
        ["stop", name, "--timeout", str(timeout)], timeout=timeout + 60, check=False
    )
    if p.returncode != 0 or incus_guest_state(name) != "STOPPED":
        log(f"graceful stop failed for {name}; forcing stop")
        incus(["stop", name, "--force", "--timeout", "60"], timeout=120, check=False)
    deadline = time.time() + 120
    while time.time() < deadline:
        if incus_guest_state(name) == "STOPPED":
            return True
        time.sleep(2)
    raise BackupError(f"guest {name} did not stop")


def start_guest(name, timeout=300):
    p = incus(["start", name], timeout=180, check=False)
    if p.returncode != 0:
        raise BackupError(
            f"failed to start {name}: {(p.stdout or '')[-1000:]} {(p.stderr or '')[-1000:]}"
        )
    wait_guest_running(name, timeout=timeout)


def sync_guest(name):
    incus(["exec", "-T", name, "--", "sync"], timeout=120, check=False)


def load_catalog():
    try:
        import yaml

        data = yaml.safe_load(CATALOG.read_text()) or {}
    except Exception:  # noqa: BLE001 - catalog is optional metadata for ordering
        return {"guests": {}}
    return data if isinstance(data, dict) else {"guests": {}}


def mgmt_guest_name(catalog):
    for name, guest in (catalog.get("guests") or {}).items():
        if isinstance(guest, dict) and guest.get("role") == "management":
            return name
    return "mgmt"


def start_order(catalog, names):
    guests = catalog.get("guests") or {}

    def key(name):
        guest = guests.get(name) or {}
        role = guest.get("role") if isinstance(guest, dict) else ""
        return (ROLE_START_RANK.get(role, 99), name)

    return sorted(names, key=key)


def internal_volumes(pool="local"):
    """Volumes configured for Incus internal backups/images are not guest data."""
    names = set()
    for key in (
        "storage.backups_volume",
        "storage.images_volume",
        "storage.logs_volume",
    ):
        p = incus(["config", "get", key], timeout=30, check=False)
        if p.returncode != 0:
            continue
        value = (p.stdout or "").strip()
        prefix = f"{pool}/"
        if value.startswith(prefix):
            names.add(value[len(prefix) :])
    return names


def custom_volumes():
    p = incus(["storage", "volume", "list", "local", "--format", "json"], timeout=120)
    try:
        rows = json.loads(p.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise BackupError("could not parse storage volume list") from exc
    skip = internal_volumes("local")
    return sorted(
        str(row["name"])
        for row in rows
        if isinstance(row, dict)
        and row.get("type") == "custom"
        and row.get("name")
        and str(row["name"]) not in skip
    )


def tar_bytes(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for arcname, data, mode in files:
            info = tarfile.TarInfo(name=arcname)
            info.size = len(data)
            info.mode = mode
            info.uid = 0
            info.gid = 0
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def secrets_tar_bytes():
    if not SECRETS.is_dir():
        raise BackupError(f"secrets directory is missing: {SECRETS}")
    files = []
    for path in sorted(SECRETS.rglob("*")):
        if path.is_file() and not path.is_symlink():
            files.append(
                (path.relative_to(SECRETS).as_posix(), path.read_bytes(), 0o600)
            )
    return tar_bytes(files)


def tofu_state_tar_bytes():
    if not TOFU_STATE.is_file():
        raise BackupError(f"OpenTofu state is missing: {TOFU_STATE}")
    files = [("terraform.tfstate", TOFU_STATE.read_bytes(), 0o600)]
    if TOFU_LOCK.is_file():
        files.append((".terraform.lock.hcl", TOFU_LOCK.read_bytes(), 0o600))
    return tar_bytes(files)


def git_bundle_bytes():
    if not BARE.is_dir():
        raise BackupError(f"bare repository is missing: {BARE}")
    pw = pwd.getpwnam("deploy")
    tmpdir = Path(tempfile.mkdtemp(prefix="atlas-bundle-", dir="/tmp"))
    try:
        os.chmod(tmpdir, 0o700)
        os.chown(tmpdir, pw.pw_uid, pw.pw_gid)
        out = tmpdir / "repo.bundle"
        run(
            [
                "sudo",
                "-u",
                "deploy",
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
                "bundle",
                "create",
                str(out),
                "--all",
            ],
            timeout=300,
        )
        return out.read_bytes()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def incusos_system_backup_bytes():
    """Fetch the host IncusOS system backup (contains host state/keys)."""
    return run_bytes(
        ["incus", "query", "-X", "POST", "atlas:/os/1.0/system/:backup"],
        timeout=300,
    )


def collect_host_info():
    info = {"collected_at": now_utc()}
    p = run(["incus", "--version"], check=False, timeout=30)
    if p.returncode == 0:
        info["client_version"] = p.stdout.strip()
    p = run(["incus", "config", "show"], check=False, timeout=60)
    if p.returncode == 0:
        config = {}
        for line in p.stdout.splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip()
            if key == "core.metrics_address" or key.startswith("logging."):
                config[key] = value.strip()
        info["config"] = config
    return info


def capture_infra():
    nets = json.loads(
        incus(["network", "list", "--format", "json"], timeout=60).stdout or "[]"
    )
    profiles = json.loads(
        incus(["profile", "list", "--format", "json"], timeout=60).stdout or "[]"
    )
    net = next((n for n in nets if n.get("name") == "homelab0"), None)
    prof = next((p for p in profiles if p.get("name") == "homelab"), None)
    if not net:
        raise BackupError("homelab0 network not found on host")
    if not prof:
        raise BackupError("homelab profile not found on host")
    net_cfg = {
        k: str(v)
        for k, v in (net.get("config") or {}).items()
        if not k.startswith("volatile.")
    }
    prof_cfg = {
        k: str(v)
        for k, v in (prof.get("config") or {}).items()
        if not k.startswith("volatile.")
    }
    return {
        "network": {
            "name": net.get("name", "homelab0"),
            "description": net.get("description", ""),
            "config": net_cfg,
        },
        "profile": {
            "name": prof.get("name", "homelab"),
            "description": prof.get("description", ""),
            "config": prof_cfg,
            "devices": prof.get("devices") or {},
        },
    }


def repo_commit_info():
    head = ""
    dirty = False
    p = run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(REPO), "rev-parse", "HEAD"],
        check=False,
        timeout=30,
    )
    if p.returncode == 0:
        head = p.stdout.strip()
    p = run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(REPO),
            "status",
            "--porcelain",
        ],
        check=False,
        timeout=30,
    )
    if p.returncode == 0:
        dirty = bool(p.stdout.strip())
    applied = ""
    try:
        applied = (STATE / "applied-commit").read_text().strip()
    except OSError:
        pass
    return {"head": head, "applied": applied, "dirty": dirty}


def load_targets():
    if not TARGETS_DIR.is_dir():
        return {}
    targets = {}
    for path in sorted(TARGETS_DIR.glob("*.json")):
        cfg = rt.load_target(path)
        name = str(cfg.get("name"))
        if name in targets:
            raise BackupError(f"duplicate target name {name!r} in {path}")
        targets[name] = cfg
    return targets


def primary_target(targets=None):
    targets = load_targets() if targets is None else targets
    primaries = [cfg for cfg in targets.values() if cfg.get("role") == "primary"]
    if not primaries:
        return None, targets
    if len(primaries) > 1:
        raise BackupError(
            "multiple primary backup targets configured: "
            + ", ".join(sorted(str(cfg["name"]) for cfg in primaries))
        )
    return primaries[0], targets


def _snapshot_id_from_output(text):
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("snapshot_id"):
            return str(obj["snapshot_id"])
    return None


def restic_backup_command(
    target, filename, command, *, run_id, host, extra_tag=None, timeout=21600
):
    tags = [TAG]
    if extra_tag:
        tags.append(extra_tag)
    tags.append(f"run:{run_id}")
    args = [
        "--no-cache",
        "backup",
        "--json",
        "--stdin-from-command",
        "--stdin-filename",
        filename,
        "--host",
        host,
        "--tag",
        ",".join(tags),
        "--",
    ] + list(command)
    started = time.monotonic()
    last_log = started
    summary = {}

    def on_json(obj):
        nonlocal last_log, summary
        if obj.get("message_type") == "summary":
            summary = obj
            return
        if obj.get("message_type") != "status":
            return
        bytes_done = obj.get("bytes_done")
        if not isinstance(bytes_done, (int, float)):
            return
        now = time.monotonic()
        if now - last_log < PROGRESS_INTERVAL:
            return
        elapsed = max(now - started, 0.001)
        log(
            f"backup {filename}: {bytes_done / 1048576:.1f} MiB read "
            f"in {elapsed:.0f}s ({bytes_done / elapsed / 1048576:.1f} MiB/s)"
        )
        last_log = now

    p = rt.run_restic_stream(target, args, timeout=timeout, on_json=on_json)
    out = rt.decode_output(p)
    snapshot_id = _snapshot_id_from_output(out) or summary.get("snapshot_id")
    if not snapshot_id:
        raise BackupError(f"restic did not report a snapshot id for {filename}")
    elapsed = max(time.monotonic() - started, 0.001)
    details = [f"done in {elapsed:.1f}s"]
    processed = summary.get("total_bytes_processed")
    if isinstance(processed, (int, float)):
        details.append(f"{processed / 1048576:.1f} MiB read")
        details.append(f"{processed / elapsed / 1048576:.1f} MiB/s")
    added = summary.get("data_added")
    if isinstance(added, (int, float)):
        details.append(f"{added / 1048576:.1f} MiB added")
    packed = summary.get("data_added_packed")
    if isinstance(packed, (int, float)):
        details.append(f"{packed / 1048576:.1f} MiB stored")
    log(f"backup {filename}: " + ", ".join(details))
    return snapshot_id


def collect_platform_items(meta):
    if not SITE_ENV.is_file():
        raise BackupError(f"site.env is missing: {SITE_ENV}")
    items = [
        (
            "manifest.json",
            (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode(),
            0o600,
        )
    ]
    items.append(("site.env", SITE_ENV.read_bytes(), 0o600))
    if CATALOG.is_file():
        items.append(("catalog.yaml", CATALOG.read_bytes(), 0o600))
    items.append(("secrets.tar", secrets_tar_bytes(), 0o600))
    items.append(("tofu-state.tar", tofu_state_tar_bytes(), 0o600))
    items.append(("git.bundle", git_bundle_bytes(), 0o600))
    crt = INCUS_CONF_DIR / "client.crt"
    key = INCUS_CONF_DIR / "client.key"
    if not crt.is_file() or not key.is_file():
        raise BackupError(
            f"management Incus client certificate missing under {INCUS_CONF_DIR}"
        )
    items.append(("mgmt-client.crt", crt.read_bytes(), 0o600))
    items.append(("mgmt-client.key", key.read_bytes(), 0o600))
    host_info = collect_host_info()
    items.append(
        (
            "host.json",
            (json.dumps(host_info, indent=2, sort_keys=True) + "\n").encode(),
            0o600,
        )
    )
    items.append(("incusos-system-backup.tar.gz", incusos_system_backup_bytes(), 0o600))
    return items


def stream_platform_tar(meta, out):
    data = tar_bytes(collect_platform_items(meta))
    out.write(data)
    out.flush()


def cmd_platform_stream(args):
    try:
        meta = json.loads(Path(args.meta_file).read_text())
        stream_platform_tar(meta, sys.stdout.buffer)
    except Exception as exc:  # noqa: BLE001 - restic surfaces command failure
        print(f"platform stream failed: {exc}", file=sys.stderr)
        return 1
    return 0


def prune_repo(target, policy, *, dry_run=False, timeout=3600):
    args = [
        "forget",
        "--tag",
        TAG,
        "--group-by",
        "host,paths",
        "--keep-daily",
        str(policy["keep_daily"]),
        "--keep-weekly",
        str(policy["keep_weekly"]),
        "--keep-monthly",
        str(policy["keep_monthly"]),
    ]
    if dry_run:
        args.append("--dry-run")
    else:
        args.append("--prune")
    p = rt.run_restic(target, args, timeout=timeout)
    return rt.decode_output(p)


def copy_to_mirrors(primary, targets, host):
    results = {}
    for name, cfg in sorted(targets.items()):
        if cfg.get("role") != "mirror":
            continue
        try:
            # Copy all snapshots in the primary repository (backup runs and
            # atlas-kit snapshots) so mirrors are self-sufficient after site
            # loss.
            rt.copy_snapshots(primary, cfg, timeout=21600)
            results[name] = {"state": "copied"}
        except Exception as exc:
            results[name] = {"state": "failed", "error": str(exc)[-1000:]}
            raise BackupError(f"mirror copy to {name} failed: {exc}") from exc
    return results


def create_backup():
    started = time.time()
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    status = {
        "state": "running",
        "started_at": now_utc(),
        "updated_at": now_utc(),
        "run_id": run_id,
    }
    primary, targets = primary_target()
    if primary is None:
        status.update(
            {
                "state": "disabled",
                "updated_at": now_utc(),
                "reason": "no primary backup target is configured",
                "duration_s": 0,
            }
        )
        write_status(status)
        print("backup disabled: no primary backup target is configured")
        return 0
    status["target"] = primary.get("name")
    write_status(status)
    lockf = None
    timers = []
    meta_file = None
    try:
        write_status(status)
        STATE.mkdir(parents=True, exist_ok=True)
        lockf = LOCK.open("w")
        lock_deadline = time.monotonic() + 900
        while True:
            try:
                fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= lock_deadline:
                    raise BackupError(
                        "reconcile, snapshot or another backup is still running "
                        "after 900s"
                    ) from exc
                log("waiting for active reconcile/snapshot/backup to finish")
                time.sleep(5)
        timers = pause_timers()
        catalog = load_catalog()
        mgmt = mgmt_guest_name(catalog)
        states = incus_guests()
        if not states:
            raise BackupError(
                "host reports no guests; refusing to create an empty backup"
            )
        catalog_guests = list((catalog.get("guests") or {}).keys())
        missing = [name for name in catalog_guests if name not in states]
        if missing:
            raise BackupError(f"catalog guests missing from host: {missing}")
        if not catalog_guests:
            raise BackupError("catalog has no guests")
        order = start_order(catalog, catalog_guests)
        export_order = [name for name in order if name != mgmt]
        site = read_env_file(SITE_ENV)
        site_hostname = site.get("SITE_HOSTNAME", "atlas")
        lab_domain = site.get("LAB_DOMAIN", "")
        guests_meta = {}
        for name in export_order:
            log(f"backing up guest {name}")
            guest = (catalog.get("guests") or {}).get(name) or {}
            was_running = states.get(name) == "RUNNING"
            snap_id = None
            try:
                if was_running:
                    stop_guest(name)
                snap_id = restic_backup_command(
                    primary,
                    f"guests/{name}.tar",
                    [
                        "incus",
                        "export",
                        name,
                        "-",
                        "--instance-only",
                        "--compression=none",
                    ],
                    run_id=run_id,
                    host=site_hostname,
                    extra_tag=f"guest:{name}",
                )
            finally:
                if was_running:
                    start_guest(name)
            guests_meta[name] = {
                "snapshot_id": snap_id,
                "type": guest.get("type", ""),
                "role": guest.get("role", ""),
                "ipv4": guest.get("ipv4", ""),
                "was_running": was_running,
                "live_export": False,
                "file": f"guests/{name}.tar",
            }
        if mgmt in catalog_guests:
            log(f"backing up management guest {mgmt} (live)")
            sync_guest(mgmt)
            snap_id = restic_backup_command(
                primary,
                f"guests/{mgmt}.tar",
                ["incus", "export", mgmt, "-", "--instance-only", "--compression=none"],
                run_id=run_id,
                host=site_hostname,
                extra_tag=f"guest:{mgmt}",
            )
            guest = (catalog.get("guests") or {}).get(mgmt) or {}
            guests_meta[mgmt] = {
                "snapshot_id": snap_id,
                "type": guest.get("type", "container"),
                "role": "management",
                "ipv4": guest.get("ipv4", ""),
                "was_running": True,
                "live_export": True,
                "file": f"guests/{mgmt}.tar",
            }
        volumes_meta = {}
        for vol in custom_volumes():
            log(f"backing up volume {vol}")
            snap_id = restic_backup_command(
                primary,
                f"volumes/{vol}.tar",
                [
                    "incus",
                    "storage",
                    "volume",
                    "export",
                    "local",
                    vol,
                    "-",
                    "--volume-only",
                    "--compression=none",
                ],
                run_id=run_id,
                host=site_hostname,
                extra_tag=f"volume:{vol}",
            )
            volumes_meta[vol] = {
                "snapshot_id": snap_id,
                "pool": "local",
                "file": f"volumes/{vol}.tar",
            }
        commits = repo_commit_info()
        manifest = {
            "format": FORMAT,
            "run_id": run_id,
            "created_at": now_utc(),
            "hostname": os.uname().nodename,
            "site_hostname": site_hostname,
            "lab_domain": lab_domain,
            "repo_commit": commits["head"],
            "applied_commit": commits["applied"],
            "repo_dirty": commits["dirty"],
            "guests": guests_meta,
            "volumes": volumes_meta,
            "start_order": order,
            "infra": capture_infra(),
            "host": collect_host_info(),
            "notes": [
                "guest snapshots are full exports excluding instance snapshots",
                f"management guest {mgmt} is exported live with timers paused",
                "host system backup includes IncusOS state and storage keys",
            ],
        }
        STATE.mkdir(parents=True, exist_ok=True)
        meta_file = STATE / f"backup-meta-{run_id}.json"
        meta_file.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.chmod(meta_file, 0o600)
        log("writing platform snapshot")
        platform_snapshot_id = restic_backup_command(
            primary,
            "platform.tar",
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "platform-stream",
                str(meta_file),
            ],
            run_id=run_id,
            host=site_hostname,
            extra_tag="platform",
        )
        copies = copy_to_mirrors(primary, targets, site_hostname)
        prune_result = None
        try:
            prune_repo(primary, load_policy())
            prune_result = "ok"
        except Exception as exc:  # noqa: BLE001 - the backup itself is complete
            log(f"retention prune failed (backup is valid): {exc}")
            prune_result = f"error: {str(exc)[-300:]}"
        status.update(
            {
                "state": "success",
                "updated_at": now_utc(),
                "duration_s": round(time.time() - started, 1),
                "platform_snapshot_id": platform_snapshot_id,
                "guests": sorted(guests_meta),
                "volumes": sorted(volumes_meta),
                "mirrors": copies,
                "prune": prune_result,
                "repo_commit": commits["head"],
            }
        )
        write_status(status)
        print(
            json.dumps(
                {
                    "run_id": run_id,
                    "target": primary.get("name"),
                    "guests": sorted(guests_meta),
                    "platform_snapshot_id": platform_snapshot_id,
                    "mirrors": sorted(copies),
                },
                sort_keys=True,
            )
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        status.update(
            {
                "state": "failed",
                "updated_at": now_utc(),
                "duration_s": round(time.time() - started, 1),
                "error": str(exc)[-2000:],
            }
        )
        write_status(status)
        log(f"backup failed: {exc}")
        return 1
    finally:
        if meta_file is not None:
            with contextlib.suppress(OSError):
                meta_file.unlink()
        restore_timers(timers)
        if lockf is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(lockf, fcntl.LOCK_UN)
                lockf.close()


def load_target_by_name(name=None):
    targets = load_targets()
    if name:
        if name not in targets:
            raise BackupError(f"unknown backup target: {name}")
        return targets[name], targets
    primary, targets = primary_target(targets)
    if primary is None:
        raise BackupError("no primary backup target is configured")
    return primary, targets


def cmd_target_init(args):
    target, targets = load_target_by_name(args.name)
    rt.validate_target(target)
    initialized, _ = rt.repo_initialized(target)
    if not initialized:
        source = None
        if target.get("role") == "mirror":
            primary, _ = primary_target(targets)
            if primary and primary.get("name") != target.get("name"):
                source = primary
        rt.init_repo(target, source_cfg=source)
    snaps = rt.snapshots(target)
    print(
        json.dumps(
            {
                "status": "initialized",
                "name": target.get("name"),
                "kind": target.get("kind"),
                "role": target.get("role"),
                "snapshots": len(snaps),
            },
            sort_keys=True,
        )
    )
    return 0


def cmd_target_test(args):
    target, _ = load_target_by_name(args.name)
    rt.validate_target(target)
    initialized, _ = rt.repo_initialized(target)
    if not initialized:
        raise BackupError(f"target {target.get('name')} repository is not initialized")
    snaps = rt.snapshots(target)
    print(
        json.dumps(
            {
                "status": "ok",
                "name": target.get("name"),
                "kind": target.get("kind"),
                "role": target.get("role"),
                "snapshots": len(snaps),
            },
            sort_keys=True,
        )
    )
    return 0


def cmd_list(args):
    target, _ = load_target_by_name(args.target)
    snaps = rt.snapshots(target)
    runs = {}
    kit = []
    for snap in snaps:
        tags = snap.get("tags") or []
        if "atlas-kit" in tags:
            kit.append(snap)
            continue
        if TAG not in tags:
            continue
        run_tag = next((t for t in tags if t.startswith("run:")), None)
        run_id = run_tag[4:] if run_tag else "unknown"
        entry = runs.setdefault(
            run_id,
            {
                "run_id": run_id,
                "time": snap.get("time"),
                "guests": {},
                "platform": None,
            },
        )
        if "platform" in tags:
            entry["platform"] = snap.get("short_id")
        for tag in tags:
            if tag.startswith("guest:"):
                entry["guests"][tag[6:]] = snap.get("short_id")
            if tag.startswith("volume:"):
                entry.setdefault("volumes", {})[tag[7:]] = snap.get("short_id")
    print(
        json.dumps(
            {
                "target": target.get("name"),
                "runs": sorted(runs.values(), key=lambda r: r["run_id"], reverse=True),
                "kit_snapshots": [
                    {"short_id": s.get("short_id"), "time": s.get("time")} for s in kit
                ],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def cmd_status(_args):
    if STATUS.is_file():
        print(STATUS.read_text().strip())
    else:
        print(json.dumps({"state": "none"}, sort_keys=True))
    return 0


def cmd_verify(args):
    target, _ = load_target_by_name(args.target)
    rt.validate_target(target)
    restic_args = ["check"]
    if args.read_data_subset:
        restic_args += ["--read-data-subset", args.read_data_subset]
    p = rt.run_restic(target, restic_args, timeout=args.timeout, check=False)
    ok = p.returncode == 0
    print(
        json.dumps(
            {
                "ok": ok,
                "target": target.get("name"),
                "output": (rt.decode_output(p) or "").strip()[-2000:],
            },
            sort_keys=True,
        )
    )
    return 0 if ok else 1


def cmd_prune(args):
    target, _ = load_target_by_name(args.target)
    rt.validate_target(target)
    if args.policy_only:
        out = prune_repo(target, load_policy(), dry_run=True)
        print(
            json.dumps(
                {"target": target.get("name"), "dry_run": True, "output": out[-2000:]}
            )
        )
        return 0
    out = prune_repo(target, load_policy())
    print(
        json.dumps(
            {"target": target.get("name"), "dry_run": False, "output": out[-2000:]}
        )
    )
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("create", help="run a backup to the configured target(s)")
    sub.add_parser("status", help="show last backup status").set_defaults(
        func=cmd_status
    )
    p = sub.add_parser("list", help="list backup snapshots")
    p.add_argument("--target", default=None)
    p.set_defaults(func=cmd_list)
    p = sub.add_parser("verify", help="run restic check against a target")
    p.add_argument("--target", default=None)
    p.add_argument("--read-data-subset", default="")
    p.add_argument("--timeout", type=int, default=3600)
    p.set_defaults(func=cmd_verify)
    p = sub.add_parser("prune", help="apply retention to a target")
    p.add_argument("--target", default=None)
    p.add_argument(
        "--policy-only", action="store_true", help="show/apply dry-run policy"
    )
    p.set_defaults(func=cmd_prune)
    p = sub.add_parser("target-init", help="initialize and test a target repository")
    p.add_argument("name")
    p.set_defaults(func=cmd_target_init)
    p = sub.add_parser("target-test", help="verify target repository access")
    p.add_argument("name")
    p.set_defaults(func=cmd_target_test)
    p = sub.add_parser("platform-stream", help=argparse.SUPPRESS)
    p.add_argument("meta_file")
    p.set_defaults(func=cmd_platform_stream)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "create":
        return create_backup()
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001
        log(f"{args.command} failed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
