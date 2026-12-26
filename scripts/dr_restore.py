#!/usr/bin/env python3
"""Restore Atlas guests and platform state from restic snapshots.

The operator tool (`scripts/dr.py`) prepares an isolated INCUS_CONF for the
target host and invokes these functions. Nothing in this module writes secrets
to stdout.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mgmt" / "files"))
import restic_target as rt

TAG = "atlas-dr"
FORMAT = "atlas-dr/2"
TIMER_UNITS = (
    "homelab-reconcile.timer",
    "homelab-github-sync.timer",
    "homelab-backup.timer",
    "homelab-reconcile.service",
    "homelab-github-sync.service",
    "homelab-backup.service",
)
ROLE_START_RANK = {
    "dns": 0,
    "caddy": 1,
    "management": 2,
    "update_server": 3,
    "monitoring": 4,
    "example": 5,
    "hermes": 6,
}


class RestoreError(RuntimeError):
    pass


def log(msg):
    print(
        f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {msg}",
        file=sys.stderr,
        flush=True,
    )


def incus(args, timeout=600, check=True):
    try:
        p = subprocess.run(
            ["incus"] + [str(a) for a in args],
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RestoreError(
            f"incus command timed out: {' '.join(map(str, args))}"
        ) from exc
    if check and p.returncode != 0:
        raise RestoreError(
            f"incus command failed ({p.returncode}): {' '.join(map(str, args))}\n"
            f"{(p.stdout or '')[-2000:]}\n{(p.stderr or '')[-2000:]}"
        )
    return p


def incus_json(args, timeout=120):
    p = incus(args, timeout=timeout)
    try:
        return json.loads(p.stdout or "null")
    except json.JSONDecodeError as exc:
        raise RestoreError(
            f"invalid JSON from incus {' '.join(map(str, args))}"
        ) from exc


def guest_states():
    p = incus(["list", "--format", "csv", "-c", "n,s"], timeout=120)
    states = {}
    for line in p.stdout.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 2 and parts[0]:
            states[parts[0]] = parts[1]
    return states


def guest_state(name):
    p = incus(["list", name, "--format", "csv", "-c", "s"], timeout=60, check=False)
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def wait_agent(name, timeout=300):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        p = incus(["exec", "-T", name, "--", "true"], timeout=30, check=False)
        if p.returncode == 0:
            return
        last = (p.stderr or p.stdout or "").strip()[-500:]
        time.sleep(2)
    raise RestoreError(f"guest {name} did not become exec-ready in {timeout}s: {last}")


def wait_running(name, timeout=300):
    deadline = time.time() + timeout
    state = ""
    while time.time() < deadline:
        state = guest_state(name) or ""
        if state == "RUNNING":
            return
        time.sleep(2)
    raise RestoreError(
        f"guest {name} did not become RUNNING in {timeout}s (state={state!r})"
    )


def trust_rows():
    data = incus_json(["config", "trust", "list", "--format", "json"])
    if isinstance(data, dict):
        data = data.get("metadata", [])
    return data if isinstance(data, list) else []


def storage_volume_names(pool="local"):
    data = incus_json(["storage", "volume", "list", pool, "--format", "json"])
    if isinstance(data, dict):
        data = data.get("metadata", [])
    return sorted(
        str(row.get("name"))
        for row in (data or [])
        if isinstance(row, dict) and row.get("type") == "custom" and row.get("name")
    )


def network_names():
    data = incus_json(["network", "list", "--format", "json"])
    if isinstance(data, dict):
        data = data.get("metadata", [])
    return {str(row.get("name")): row for row in (data or []) if isinstance(row, dict)}


def profile_names():
    data = incus_json(["profile", "list", "--format", "json"])
    if isinstance(data, dict):
        data = data.get("metadata", [])
    return {str(row.get("name")): row for row in (data or []) if isinstance(row, dict)}


def manifest_mgmt(manifest):
    for name, guest in (manifest.get("guests") or {}).items():
        if guest.get("role") == "management":
            return name
    return "mgmt"


def start_order(manifest):
    guests = manifest.get("guests") or {}
    order = [str(n) for n in (manifest.get("start_order") or []) if n in guests]
    for name in guests:
        if name not in order:
            order.append(name)

    def key(name):
        role = (guests.get(name) or {}).get("role") or ""
        return (ROLE_START_RANK.get(role, 99), order.index(name))

    return sorted(guests, key=key)


def delete_existing(manifest):
    states = guest_states()
    if not states:
        return
    log(f"removing existing instances: {sorted(states)}")
    for name in sorted(states, key=str, reverse=True):
        incus(["delete", name, "--force"], timeout=600)
    for name in storage_volume_names("local"):
        incus(["storage", "volume", "delete", "local", name], timeout=300, check=False)
    infra = manifest.get("infra") or {}
    net_name = ((infra.get("network") or {}).get("name")) or "homelab0"
    prof_name = ((infra.get("profile") or {}).get("name")) or "homelab"
    if net_name in network_names():
        incus(["network", "delete", net_name], timeout=300)
    if prof_name in profile_names():
        incus(["profile", "delete", prof_name], timeout=300)


def create_infra(manifest):
    infra = manifest.get("infra") or {}
    net = infra.get("network") or {}
    prof = infra.get("profile") or {}
    net_name = net.get("name") or "homelab0"
    prof_name = prof.get("name") or "homelab"
    net_config = net.get("config") or {
        "ipv4.address": "10.10.0.1/24",
        "ipv4.nat": "true",
        "ipv6.address": "none",
    }
    prof_config = prof.get("config") or {"security.nesting": "false"}
    if net_name in network_names():
        raise RestoreError(f"network {net_name} already exists (host is not fresh)")
    if prof_name in profile_names():
        raise RestoreError(f"profile {prof_name} already exists (host is not fresh)")
    args = ["network", "create", net_name, "--type", "bridge"]
    args += [f"{k}={v}" for k, v in sorted(net_config.items())]
    if net.get("description"):
        args += ["--description", str(net["description"])]
    incus(args, timeout=120)
    incus(["profile", "create", prof_name], timeout=120)
    if prof.get("description"):
        incus(
            [
                "profile",
                "set",
                "--property",
                prof_name,
                f"description={prof['description']}",
            ]
        )
    for key, value in sorted(prof_config.items()):
        incus(["profile", "set", prof_name, f"{key}={value}"])
    for dev_name, dev in sorted((prof.get("devices") or {}).items()):
        if not isinstance(dev, dict):
            continue
        dev_type = str(dev.get("type") or "")
        args = ["profile", "device", "add", prof_name, dev_name, dev_type]
        for key, value in sorted((dev.get("config") or {}).items()):
            args.append(f"{key}={value}")
        incus(args)
    log(f"created network {net_name} and profile {prof_name}")


def trust_mgmt_client(cert_path):
    crt = Path(cert_path)
    if not crt.is_file():
        raise RestoreError(f"management client certificate missing: {crt}")
    for row in trust_rows():
        if row.get("name") == "homelab-management":
            fp = row.get("fingerprint")
            if fp:
                incus(["config", "trust", "remove", str(fp)], timeout=120, check=False)
    incus(
        [
            "config",
            "trust",
            "add-certificate",
            str(crt),
            "--name",
            "homelab-management",
            "--description",
            "Homelab management guest",
        ],
        timeout=120,
    )


def stop_mgmt_timers(mgmt):
    for unit in TIMER_UNITS:
        incus(
            ["exec", "-T", mgmt, "--", "systemctl", "stop", unit],
            timeout=180,
            check=False,
        )
    deadline = time.time() + 30
    active = []
    while time.time() < deadline:
        active = []
        for unit in TIMER_UNITS:
            p = incus(
                ["exec", "-T", mgmt, "--", "systemctl", "is-active", unit],
                timeout=60,
                check=False,
            )
            if p.stdout.strip() == "active":
                active.append(unit)
        if not active:
            return
        for unit in active:
            incus(
                ["exec", "-T", mgmt, "--", "systemctl", "stop", unit],
                timeout=120,
                check=False,
            )
        time.sleep(1)
    raise RestoreError(f"could not stop management timers: {active}")


def fix_mgmt_cert(mgmt, host_cert, site_hostname):
    if not host_cert:
        raise RestoreError(
            "host certificate is required to repair the management guest"
        )
    names = sorted({site_hostname or "atlas", "atlas"})
    for name in names:
        incus(
            [
                "file",
                "push",
                "-p",
                "--mode=0644",
                "--uid=0",
                "--gid=0",
                host_cert,
                f"{mgmt}/root/.config/incus/servercerts/{name}.crt",
            ],
            timeout=120,
        )
    deadline = time.time() + 120
    last = ""
    while time.time() < deadline:
        p = incus(
            ["exec", "-T", mgmt, "--", "incus", "list", "--format", "csv"],
            timeout=60,
            check=False,
        )
        if p.returncode == 0:
            return
        last = (p.stderr or p.stdout or "").strip()[-1000:]
        time.sleep(2)
    raise RestoreError(
        f"management guest cannot reach the host Incus API after restore: {last}"
    )


def wait_hermes_ssh(mgmt, ip, timeout=300):
    if not ip:
        return
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = incus(
            ["exec", "-T", mgmt, "--", "ssh-keyscan", "-T", "5", "-t", "ed25519", ip],
            timeout=30,
            check=False,
        )
        if p.returncode == 0 and "ssh-ed25519" in (p.stdout or ""):
            return
        time.sleep(3)
    raise RestoreError(f"Hermes SSH at {ip} did not come up within {timeout}s")


# -- Restic snapshot lookup and extraction ---------------------------------
def _tag_value(tags, prefix):
    for tag in tags or []:
        if tag.startswith(prefix):
            return tag[len(prefix) :]
    return None


def snapshot_index(cfg):
    """Return {run_id: {'platform': id, 'guests': {name: id}, 'volumes': {name: id}}}."""
    runs = {}
    for snap in rt.snapshots(cfg):
        tags = snap.get("tags") or []
        if TAG not in tags:
            continue
        run_id = _tag_value(tags, "run:") or "unknown"
        entry = runs.setdefault(run_id, {"platform": None, "guests": {}, "volumes": {}})
        if "platform" in tags:
            entry["platform"] = snap["id"]
        guest = _tag_value(tags, "guest:")
        if guest:
            entry["guests"][guest] = snap["id"]
        volume = _tag_value(tags, "volume:")
        if volume:
            entry["volumes"][volume] = snap["id"]
    return runs


def select_run(cfg, run="latest"):
    runs = snapshot_index(cfg)
    if not runs:
        raise RestoreError("no Atlas backup snapshots found in the repository")
    if run in (None, "", "latest"):
        complete = [rid for rid, entry in runs.items() if entry.get("platform")]
        if not complete:
            raise RestoreError("no backup run with a platform snapshot was found")
        run_id = max(complete)
    else:
        if run not in runs:
            raise RestoreError(
                f"backup run {run!r} not found (available: {sorted(runs)})"
            )
        run_id = run
    entry = runs[run_id]
    if not entry.get("platform"):
        raise RestoreError(f"backup run {run_id} has no platform snapshot")
    return run_id, entry


def restic_dump_to_file(cfg, snapshot_id, path, out_path, timeout=21600):
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = rt.restic_cmd(cfg, ["dump", snapshot_id, path])
    env = rt.target_env(cfg)
    with open(out_path, "wb") as out:
        p = subprocess.run(
            cmd,
            env=env,
            check=False,
            stdout=out,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    if p.returncode != 0:
        raise RestoreError(
            f"restic dump failed ({p.returncode}) for {path}: "
            + (p.stderr or b"").decode(errors="replace")[-2000:]
        )
    if out_path.stat().st_size == 0:
        raise RestoreError(f"restic dump of {path} produced no data")
    return out_path


def stream_restic_dump(cfg, snapshot_id, path, command, timeout=21600):
    """Pipe a restic dump through gzip into an import command's stdin.

    Guest and volume exports are uncompressed tar archives for restic dedupe,
    which can be very large when a VM disk contains lots of zero blocks.
    Compressing the restore stream keeps the upload to the target fast.
    """
    cmd = rt.restic_cmd(cfg, ["dump", snapshot_id, path])
    env = rt.target_env(cfg)
    with (
        tempfile.TemporaryFile() as restic_err,
        tempfile.TemporaryFile() as gzip_err,
        tempfile.TemporaryFile() as import_err,
        tempfile.TemporaryFile() as import_out,
    ):
        restic_proc = subprocess.Popen(
            cmd, env=env, stdout=subprocess.PIPE, stderr=restic_err
        )
        gzip_proc = None
        import_proc = None
        try:
            gzip_proc = subprocess.Popen(
                ["gzip", "-1", "-c"],
                stdin=restic_proc.stdout,
                stdout=subprocess.PIPE,
                stderr=gzip_err,
            )
            if restic_proc.stdout is not None:
                restic_proc.stdout.close()
            import_proc = subprocess.Popen(
                [str(a) for a in command],
                stdin=gzip_proc.stdout,
                stdout=import_out,
                stderr=import_err,
            )
            if gzip_proc.stdout is not None:
                gzip_proc.stdout.close()
            try:
                import_proc.wait(timeout=timeout)
                gzip_proc.wait(timeout=timeout)
                restic_proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise RestoreError(
                    f"streamed restore timed out after {timeout}s for {path}"
                ) from exc
        finally:
            for proc in (import_proc, gzip_proc, restic_proc):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait()
        restic_err.seek(0)
        gzip_err.seek(0)
        import_err.seek(0)
        import_out.seek(0)
        restic_msg = restic_err.read().decode(errors="replace")[-2000:]
        gzip_msg = gzip_err.read().decode(errors="replace")[-2000:]
        import_msg = (import_err.read() + import_out.read()).decode(errors="replace")[
            -2000:
        ]
    if (
        restic_proc.returncode != 0
        or gzip_proc.returncode != 0
        or import_proc.returncode != 0
    ):
        raise RestoreError(
            f"streamed restore failed for {path}: "
            f"restic={restic_proc.returncode} "
            f"gzip={gzip_proc.returncode} import={import_proc.returncode}\n"
            f"restic: {restic_msg}\ngzip: {gzip_msg}\nimport: {import_msg}"
        )


def extract_platform(cfg, platform_snapshot_id, workdir):
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    os.chmod(workdir, 0o700)
    tar_path = workdir / "platform.tar"
    restic_dump_to_file(cfg, platform_snapshot_id, "/platform.tar", tar_path)
    dest = workdir / "platform"
    dest.mkdir(exist_ok=True)
    with tarfile.open(tar_path) as tar:
        for member in tar.getmembers():
            name = Path(member.name)
            if name.is_absolute() or ".." in name.parts:
                raise RestoreError(f"unsafe platform tar path: {member.name!r}")
        tar.extractall(dest, filter="data")
    try:
        manifest = json.loads((dest / "manifest.json").read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RestoreError(
            f"platform snapshot has no valid manifest.json: {exc}"
        ) from exc
    if manifest.get("format") != FORMAT:
        raise RestoreError(f"unsupported backup format: {manifest.get('format')!r}")
    return manifest, dest


def verify_repo(cfg, timeout=14400):
    log("verifying restic repository")
    rt.run_restic(cfg, ["check"], timeout=timeout)


def import_volumes(cfg, entry, manifest, workdir):
    names = []
    for name, meta in sorted((manifest.get("volumes") or {}).items()):
        sid = entry["volumes"].get(name)
        if not sid:
            raise RestoreError(f"backup has no snapshot for volume {name}")
        log(f"importing volume {name}")
        pool = meta.get("pool") or "local"
        stream_restic_dump(
            cfg,
            sid,
            f"/volumes/{name}.tar",
            ["incus", "storage", "volume", "import", pool, "-", name],
        )
        names.append(name)
    return sorted(names)


def import_guests(cfg, entry, manifest, workdir, names=None):
    guests = manifest.get("guests") or {}
    if not guests:
        raise RestoreError("manifest has no guests")
    wanted = start_order(manifest) if names is None else list(names)
    imported = []
    for name in wanted:
        if name not in guests:
            raise RestoreError(f"guest {name} is not present in the backup manifest")
        sid = entry["guests"].get(name)
        if not sid:
            raise RestoreError(f"backup run has no snapshot for guest {name}")
        log(f"importing guest {name}")
        stream_restic_dump(
            cfg,
            sid,
            f"/guests/{name}.tar",
            ["incus", "import", "-", name, "--storage", "local"],
        )
        state = guest_state(name)
        if state == "RUNNING":
            incus(["stop", name, "--timeout", "60"], timeout=120, check=False)
        if guest_state(name) != "STOPPED":
            raise RestoreError(
                f"imported guest {name} is not stopped (state={guest_state(name)!r})"
            )
        imported.append(name)
    return sorted(imported)


def _stage_repo_tree(site, repo_root, commit):
    """Populate a clean repository tree for bootstrap-finalize rendering."""
    repo_root = Path(repo_root)
    archive_commit = ""
    if (repo_root / ".git").exists():
        if commit:
            p = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_root),
                    "cat-file",
                    "-e",
                    f"{commit}^{{commit}}",
                ],
                capture_output=True,
                check=False,
            )
            if p.returncode == 0:
                archive_commit = commit
        if not archive_commit:
            p = subprocess.run(
                ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
                capture_output=True,
                check=False,
            )
            if p.returncode == 0:
                log(
                    f"backup commit {commit or '(none)'} not present locally; using HEAD"
                )
                archive_commit = "HEAD"
    if archive_commit:
        archive = subprocess.run(
            ["git", "-C", str(repo_root), "archive", archive_commit],
            capture_output=True,
            check=False,
        )
        if archive.returncode == 0:
            tar = subprocess.run(
                ["tar", "-x", "-C", str(site)],
                input=archive.stdout,
                capture_output=True,
                check=False,
            )
            if tar.returncode == 0:
                log(f"staged repository tree from git commit {archive_commit}")
                return
        log("git archive failed; falling back to a clean working-tree bundle")
    else:
        log("operator checkout has no git metadata; using a clean working-tree bundle")
    bundle = Path(site).parent / "repo-bundle.tar.gz"
    p = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "make_repo_bundle.py"),
            "--root",
            str(repo_root),
            "--out",
            str(bundle),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if p.returncode != 0:
        raise RestoreError(
            "could not stage repository tree for finalize: "
            + (p.stderr or p.stdout or "")[-1000:]
        )
    try:
        with tarfile.open(bundle, "r:gz") as tarf:
            tarf.extractall(site, filter="data")
    finally:
        bundle.unlink(missing_ok=True)


def finalize_restored_host(
    workdir,
    manifest,
    host_cert,
    *,
    site_env_override=None,
    repo_root=ROOT,
):
    platform_dir = Path(workdir) / "platform"
    site_env = None
    if site_env_override:
        site_env = Path(site_env_override)
    elif (platform_dir / "site.env").is_file():
        site_env = platform_dir / "site.env"
    elif (Path(repo_root) / "site.env").is_file():
        site_env = Path(repo_root) / "site.env"
    if site_env is None or not site_env.is_file():
        raise RestoreError("no site.env found in backup or operator checkout")
    site = Path(workdir) / "site"
    site.mkdir(parents=True, exist_ok=True)
    commit = str(manifest.get("repo_commit") or "")
    _stage_repo_tree(site, repo_root, commit)
    shutil.copy2(site_env, site / "site.env")
    os.chmod(site / "site.env", 0o600)
    tofu_dir = Path(workdir) / "tofu"
    tofu_dir.mkdir(parents=True, exist_ok=True)
    tofu_archive = platform_dir / "tofu-state.tar"
    if not tofu_archive.is_file():
        raise RestoreError("platform snapshot is missing tofu-state.tar")
    with tarfile.open(tofu_archive) as tarf:
        tarf.extractall(tofu_dir, filter="data")
    if not (tofu_dir / "terraform.tfstate").is_file():
        raise RestoreError("tofu-state.tar has no terraform.tfstate")
    p = subprocess.run(
        [
            sys.executable,
            str(site / "scripts" / "render_config.py"),
            "--homelab",
            str(site / "config" / "homelab.yaml"),
            "--site-env",
            str(site / "site.env"),
            "--out",
            str(site / "out" / "render"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if p.returncode != 0:
        raise RestoreError(
            f"render_config.py failed ({p.returncode}): "
            f"{(p.stdout or '')[-2000:]}\n{(p.stderr or '')[-2000:]}"
        )
    env = os.environ.copy()
    env["ANSIBLE_CONFIG"] = str(site / "ansible" / "ansible.cfg")
    ansible_args = [
        "ansible-playbook",
        "-i",
        str(site / "out" / "render" / "inventory" / "hosts.yml"),
        "playbooks/bootstrap-finalize.yml",
        "-e",
        f"tofu_state_path={tofu_dir / 'terraform.tfstate'}",
        "-e",
        f"incus_server_cert_path={host_cert}",
    ]
    lock = tofu_dir / ".terraform.lock.hcl"
    if lock.is_file():
        ansible_args += ["-e", f"tofu_lock_path={lock}"]
    p = subprocess.run(
        ansible_args,
        cwd=str(site / "ansible"),
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if p.returncode != 0:
        raise RestoreError(
            f"bootstrap-finalize.yml failed ({p.returncode}):\n"
            f"{(p.stdout or '')[-4000:]}\n{(p.stderr or '')[-4000:]}"
        )
    mgmt = manifest_mgmt(manifest)
    incus(
        ["exec", "-T", mgmt, "--", "/usr/local/sbin/homelab-reconcile"],
        timeout=3600,
        check=False,
    )
    status_path = Path(workdir) / "reconcile-status.json"
    deadline = time.time() + 600
    last = {}
    while time.time() < deadline:
        p = incus(
            [
                "exec",
                "-T",
                mgmt,
                "--",
                "cat",
                "/var/lib/homelab/reconcile-status.json",
            ],
            timeout=60,
            check=False,
        )
        if p.returncode == 0 and p.stdout.strip():
            try:
                last = json.loads(p.stdout)
            except json.JSONDecodeError:
                last = {}
            if last.get("state") == "healthy":
                status_path.write_text(
                    json.dumps(last, indent=2, sort_keys=True) + "\n"
                )
                return last
        time.sleep(5)
    raise RestoreError(f"reconcile did not become healthy after restore: {last}")


def restore_full(
    cfg,
    host_cert,
    *,
    run="latest",
    replace=False,
    skip_verify=False,
    site_env_override=None,
    workdir=None,
    finalize=True,
):
    if workdir is None:
        with tempfile.TemporaryDirectory(prefix="atlas-restore-") as wd:
            os.chmod(wd, 0o700)
            return restore_full(
                cfg,
                host_cert,
                run=run,
                replace=replace,
                skip_verify=skip_verify,
                site_env_override=site_env_override,
                workdir=wd,
                finalize=finalize,
            )
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    os.chmod(workdir, 0o700)
    run_id, entry = select_run(cfg, run)
    if not skip_verify:
        verify_repo(cfg)
    manifest, platform_dir = extract_platform(cfg, entry["platform"], workdir)
    missing = [
        name for name in (manifest.get("guests") or {}) if name not in entry["guests"]
    ]
    if missing:
        raise RestoreError(f"backup run {run_id} is missing guest snapshots: {missing}")
    mgmt = manifest_mgmt(manifest)
    states = guest_states()
    if states:
        if not replace:
            raise RestoreError(
                "target host is not fresh; existing instances: "
                + ", ".join(sorted(states))
                + " (pass --replace to wipe and restore)"
            )
        delete_existing(manifest)
    create_infra(manifest)
    volumes = import_volumes(cfg, entry, manifest, workdir)
    guests = import_guests(cfg, entry, manifest, workdir)
    trust_mgmt_client(platform_dir / "mgmt-client.crt")
    log(f"starting management guest {mgmt}")
    incus(["start", mgmt], timeout=180)
    wait_running(mgmt, timeout=600)
    wait_agent(mgmt, timeout=600)
    stop_mgmt_timers(mgmt)
    fix_mgmt_cert(mgmt, host_cert, manifest.get("site_hostname", "atlas"))
    for name in start_order(manifest):
        if name == mgmt or name not in guests:
            continue
        log(f"starting guest {name}")
        if guest_state(name) != "RUNNING":
            incus(["start", name], timeout=180)
        wait_running(name, timeout=600)
        wait_agent(name, timeout=600)
    hermes_ip = ((manifest.get("guests") or {}).get("hermes") or {}).get("ipv4", "")
    log("waiting for Hermes SSH")
    wait_hermes_ssh(mgmt, hermes_ip, timeout=600)
    if finalize:
        finalize_restored_host(
            workdir,
            manifest,
            host_cert,
            site_env_override=site_env_override,
        )
    summary = {
        "restored": True,
        "run_id": run_id,
        "format": manifest.get("format"),
        "mgmt": mgmt,
        "guests": guests,
        "volumes": volumes,
        "site_hostname": manifest.get("site_hostname", "atlas"),
        "workdir": str(workdir),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return summary


def restore_guest(cfg, guest, *, run="latest", replace=False, workdir=None, start=True):
    if workdir is None:
        with tempfile.TemporaryDirectory(prefix="atlas-restore-guest-") as wd:
            os.chmod(wd, 0o700)
            return restore_guest(
                cfg, guest, run=run, replace=replace, workdir=wd, start=start
            )
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    os.chmod(workdir, 0o700)
    run_id, entry = select_run(cfg, run)
    manifest, _platform_dir = extract_platform(cfg, entry["platform"], workdir)
    guests = manifest.get("guests") or {}
    if guest not in guests:
        raise RestoreError(f"guest {guest!r} is not present in backup run {run_id}")
    if guest == manifest_mgmt(manifest):
        raise RestoreError(
            "per-guest restore of the management guest is unsupported; use full restore"
        )
    sid = entry["guests"].get(guest)
    if not sid:
        raise RestoreError(f"backup run {run_id} has no snapshot for guest {guest}")
    state = guest_state(guest)
    if state is not None:
        if not replace:
            raise RestoreError(
                f"guest {guest} already exists (state={state}); pass --replace to replace it"
            )
        log(f"replacing existing guest {guest}")
        incus(["stop", guest, "--timeout", "120"], timeout=180, check=False)
        incus(["delete", guest, "--force"], timeout=600)
    path = workdir / f"guest-{guest}.tar"
    restic_dump_to_file(cfg, sid, f"/guests/{guest}.tar", path)
    incus(["import", str(path), guest, "--storage", "local"], timeout=None)
    path.unlink(missing_ok=True)
    if guest_state(guest) == "RUNNING":
        incus(["stop", guest, "--timeout", "60"], timeout=120, check=False)
    if start:
        incus(["start", guest], timeout=180)
        wait_running(guest, timeout=300)
        wait_agent(guest, timeout=300)
    summary = {
        "restored": True,
        "guest": guest,
        "run_id": run_id,
        "started": bool(start),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return summary


def _safe_relpath(path):
    rel = Path(str(path).lstrip("/"))
    if not rel.parts or ".." in rel.parts:
        raise RestoreError(f"unsafe file restore path: {path!r}")
    return rel


def _guest_root_candidates(name):
    """Yield guest-root-relative paths for an Incus export archive member."""
    name = name.lstrip("./")
    candidates = [name]
    for prefix in ("backup/container/rootfs/", "backup/container/rootfs", "rootfs/"):
        if name.startswith(prefix):
            rest = name[len(prefix) :].lstrip("/")
            if rest:
                candidates.append(rest)
    return [c for c in candidates if c]


def _extract_matching_members(tar, rel, out_dir):
    prefix = rel.as_posix()
    found = []
    for member in tar.getmembers():
        for candidate in _guest_root_candidates(member.name):
            if candidate == prefix or candidate.startswith(prefix + "/"):
                target_rel = Path(candidate)
                if target_rel.is_absolute() or ".." in target_rel.parts:
                    continue
                dest = out_dir / target_rel
                if member.isdir():
                    dest.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    src = tar.extractfile(member)
                    if src is None:
                        continue
                    with open(dest, "wb") as fh:
                        shutil.copyfileobj(src, fh)
                    os.chmod(dest, member.mode & 0o777)
                found.append(candidate)
                break
    return found


def restore_file(cfg, guest, path, out_dir, *, run="latest", workdir=None):
    if workdir is None:
        with tempfile.TemporaryDirectory(prefix="atlas-restore-file-") as wd:
            os.chmod(wd, 0o700)
            return restore_file(cfg, guest, path, out_dir, run=run, workdir=wd)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    os.chmod(workdir, 0o700)
    run_id, entry = select_run(cfg, run)
    sid = entry["guests"].get(guest)
    if not sid:
        # The guest list comes from the platform manifest; check it for a
        # clearer error before saying the snapshot is missing.
        manifest, _ = extract_platform(cfg, entry["platform"], workdir)
        if guest not in (manifest.get("guests") or {}):
            raise RestoreError(f"guest {guest!r} is not present in backup run {run_id}")
        raise RestoreError(f"backup run {run_id} has no snapshot for guest {guest}")
    rel = _safe_relpath(path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    archive = workdir / f"guest-{guest}.tar"
    restic_dump_to_file(cfg, sid, f"/guests/{guest}.tar", archive)
    found = []
    nested = []
    with tarfile.open(archive) as tar:
        names = {m.name.lstrip("./") for m in tar.getmembers()}
        for nested_name in (
            "rootfs.tar",
            "rootfs.tar.gz",
            "rootfs.tar.xz",
            "backup/container/rootfs.tar",
            "backup/container/rootfs.tar.gz",
            "backup/container/rootfs.tar.xz",
        ):
            if nested_name in names:
                nested.append(nested_name)
                break
        if nested:
            member = tar.getmember(nested[0])
            src = tar.extractfile(member)
            if src is None:
                raise RestoreError("could not read nested guest rootfs archive")
            nested_path = workdir / "rootfs.tar"
            with open(nested_path, "wb") as fh:
                shutil.copyfileobj(src, fh)
        else:
            found = _extract_matching_members(tar, rel, out_dir)
    if nested:
        with tarfile.open(workdir / "rootfs.tar", "r:*") as tar:
            found = _extract_matching_members(tar, rel, out_dir)
    if not found:
        if any(
            name.rsplit("/", 1)[-1] in ("root.img", "rootfs.img")
            or name.endswith(".qcow2")
            or name.startswith("backup/virtual-machine/")
            for name in names
        ):
            raise RestoreError(
                "guest export contains a VM disk image; file restore from a VM "
                "backup requires mounting the disk separately"
            )
        raise RestoreError(f"path {path!r} was not found in guest {guest} backup")
    summary = {
        "restored": True,
        "guest": guest,
        "run_id": run_id,
        "path": path,
        "out_dir": str(out_dir),
        "matched": len(found),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return summary
