#!/usr/bin/env python3
"""Operator-side disaster-recovery tooling for Atlas.

Subcommands configure restic backup targets on the management guest, snapshot
the operator kit into the encrypted repository, copy snapshots to rotated
drives, prune repositories, and restore guests/files onto a host.

The operator needs the repo checkout (keys/admin-client.{crt,key} and site.env)
and a target host reachable on its Incus API (default port 8443).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mgmt" / "files"))
sys.path.insert(0, str(ROOT / "scripts"))
import dr_restore
import restic_target as rt

KEYS = ROOT / "keys"
SECRETS = ROOT / "secrets"
BACKUP_SECRETS = SECRETS / "backup"
REMOTE_BACKUP = "/etc/homelab/backup"
DEFAULT_POLICY = {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 12}


class DrError(RuntimeError):
    pass


def log(msg):
    print(
        f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {msg}",
        file=sys.stderr,
        flush=True,
    )


def run(cmd, *, timeout=600, check=True, env=None, input_bytes=None):
    try:
        p = subprocess.run(
            [str(c) for c in cmd],
            check=False,
            capture_output=True,
            input=input_bytes,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise DrError(
            f"command timed out after {timeout}s: {' '.join(map(str, cmd))}"
        ) from exc
    if check and p.returncode != 0:
        raise DrError(
            f"command failed ({p.returncode}): {' '.join(map(str, cmd))}\n"
            f"{(p.stderr or b'').decode(errors='replace')[-2000:]}"
        )
    return p


def _ensure_backup_secrets_dir():
    BACKUP_SECRETS.mkdir(parents=True, exist_ok=True)
    os.chmod(BACKUP_SECRETS, 0o700)
    if SECRETS.exists():
        os.chmod(SECRETS, 0o700)


def _rel(path):
    try:
        return str(Path(path).resolve().relative_to(ROOT.resolve()))
    except ValueError:
        return str(path)


def _write_secret(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.chmod(tmp, mode)
    tmp.replace(path)


def _copy_secret_file(src, dest):
    data = Path(src).read_bytes()
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(dest).with_name(Path(dest).name + ".tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o600)
    tmp.replace(dest)


def _ensure_password(name):
    path = BACKUP_SECRETS / f"{name}.pass"
    if not path.is_file():
        _write_secret(path, secrets.token_urlsafe(32) + "\n")
    return path


def _ensure_ssh_key(name, source_key=None):
    key = BACKUP_SECRETS / f"{name}.key"
    pub = BACKUP_SECRETS / f"{name}.key.pub"
    if source_key:
        _copy_secret_file(source_key, key)
        src_pub = Path(str(source_key) + ".pub")
        if src_pub.is_file():
            _write_secret(pub, src_pub.read_text(), 0o644)
        else:
            p = run(["ssh-keygen", "-y", "-f", str(key)], timeout=30)
            _write_secret(pub, p.stdout.decode().strip() + "\n", 0o644)
    elif not key.is_file():
        run(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                f"atlas-backup-{name}",
                "-f",
                str(key),
            ],
            timeout=60,
        )
        if key.with_suffix(".key.pub").exists() and not pub.exists():
            pub.write_text(key.with_suffix(".key.pub").read_text())
            os.chmod(pub, 0o644)
    if not pub.is_file():
        p = run(["ssh-keygen", "-y", "-f", str(key)], timeout=30)
        _write_secret(pub, p.stdout.decode().strip() + "\n", 0o644)
    return key, pub


def _fetch_known_hosts(host, port, dest):
    if Path(dest).is_file() and Path(dest).stat().st_size > 0:
        return
    p = run(
        ["ssh-keyscan", "-T", "5", "-p", str(port), host],
        timeout=30,
        check=False,
    )
    text = p.stdout.decode(errors="replace")
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    if p.returncode != 0 or not lines:
        raise DrError(
            f"could not scan SSH host key for {host}:{port}: "
            f"{(p.stderr or b'').decode(errors='replace')[-500:]}"
        )
    _write_secret(dest, "\n".join(lines) + "\n", 0o644)


def _ssh_public_key(pub_path):
    return Path(pub_path).read_text().strip()


def _target_instructions(name, cfg, pub_key):
    if cfg.get("kind") != "sftp":
        return ""
    host = cfg.get("ssh_host")
    port = cfg.get("ssh_port") or 22
    user = cfg.get("ssh_user") or "backup"
    path = cfg.get("ssh_path") or "/srv/atlas-backups"
    home = f"/home/{user}"
    key_line = f"restrict {pub_key}"
    return f"""Target setup block for {name} (run on {host}, e.g. the Armbian ODROID):

  id {shlex.quote(user)} >/dev/null 2>&1 || sudo adduser --system --group --home {shlex.quote(home)} --shell /usr/sbin/nologin {shlex.quote(user)}
  sudo install -d -m 0755 -o {shlex.quote(user)} -g {shlex.quote(user)} {shlex.quote(home)}
  sudo install -d -m 0700 -o {shlex.quote(user)} -g {shlex.quote(user)} {shlex.quote(home + "/.ssh")} {shlex.quote(path)}
  printf '%s\\n' {shlex.quote(key_line)} | sudo tee -a {shlex.quote(home + "/.ssh/authorized_keys")} >/dev/null
  sudo chown {shlex.quote(user)}:{shlex.quote(user)} {shlex.quote(home + "/.ssh/authorized_keys")}
  sudo chmod 600 {shlex.quote(home + "/.ssh/authorized_keys")}

Then re-run or run: ./bin/mise run dr:target:test -- --name {name} --host <host-ip>
SSH endpoint: {user}@{host}:{port}, repository path {path}
"""


@contextlib.contextmanager
def host_context(host, port=8443):
    if not host:
        raise DrError("--host is required")
    cert = KEYS / "admin-client.crt"
    key = KEYS / "admin-client.key"
    for path, label in ((cert, "admin client certificate"), (key, "admin client key")):
        if not Path(path).is_file():
            raise DrError(f"missing {label}: {path}")
    tmp = Path(tempfile.mkdtemp(prefix="atlas-dr-incus-"))
    try:
        conf = tmp / "incus"
        (conf / "servercerts").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(key, conf / "client.key")
        shutil.copyfile(cert, conf / "client.crt")
        os.chmod(conf / "client.key", 0o600)
        # IncusOS presents a self-signed host certificate. Fetch it and pin it
        # in the isolated client config, matching the host's server certificate
        # instead of trusting the network path.
        ctx = ssl._create_unverified_context()
        try:
            with (
                socket.create_connection((host, int(port)), timeout=15) as sock,
                ctx.wrap_socket(sock, server_hostname=host) as tls,
            ):
                der = tls.getpeercert(binary_form=True)
        except OSError as exc:
            raise DrError(
                f"could not fetch host TLS certificate from {host}:{port}: {exc}"
            ) from exc
        if not der:
            raise DrError(f"host {host}:{port} did not present a TLS certificate")
        servercert = conf / "servercerts" / "atlas.crt"
        servercert.write_text(ssl.DER_cert_to_PEM_cert(der))
        (conf / "config.yml").write_text(
            "default-remote: atlas\n"
            "remotes:\n"
            "  atlas:\n"
            f"    addr: https://{host}:{port}\n"
            "    auth_type: tls\n"
            "    protocol: incus\n"
            "    public: false\n"
            "  images:\n"
            "    addr: https://images.linuxcontainers.org\n"
            "    protocol: simplestreams\n"
            "    public: true\n"
        )
        old_env = {k: os.environ.get(k) for k in ("INCUS_CONF",)}
        os.environ["INCUS_CONF"] = str(conf)
        try:
            incus(["--version"], timeout=30)
            yield SimpleContext(conf=conf, host_cert=servercert, host=host, port=port)
        finally:
            for key_name, value in old_env.items():
                if value is None:
                    os.environ.pop(key_name, None)
                else:
                    os.environ[key_name] = value
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class SimpleContext:
    def __init__(self, *, conf, host_cert, host, port):
        self.conf = conf
        self.host_cert = host_cert
        self.host = host
        self.port = port


def incus(args, timeout=600, check=True):
    try:
        p = subprocess.run(
            ["incus"] + [str(a) for a in args],
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout,
            env=os.environ.copy(),
        )
    except subprocess.TimeoutExpired as exc:
        raise DrError(f"incus command timed out: {' '.join(map(str, args))}") from exc
    if check and p.returncode != 0:
        raise DrError(
            f"incus command failed ({p.returncode}): {' '.join(map(str, args))}\n"
            f"{(p.stdout or '')[-2000:]}\n{(p.stderr or '')[-2000:]}"
        )
    return p


def _push(mgmt, local, remote, mode="0600"):
    incus(
        [
            "file",
            "push",
            "-p",
            f"--mode={mode}",
            "--uid=0",
            "--gid=0",
            str(local),
            f"{mgmt}{remote}",
        ],
        timeout=120,
    )


def _runtime_target_cfg(name, cfg):
    runtime = dict(cfg)
    if cfg.get("kind") == "sftp":
        mgmt_host = cfg.get("mgmt_ssh_host") or cfg.get("ssh_host")
        mgmt_port = cfg.get("mgmt_ssh_port") or cfg.get("ssh_port") or 22
        runtime["ssh_host"] = mgmt_host
        runtime["ssh_port"] = int(mgmt_port)
        runtime["repo"] = f"sftp:{cfg['ssh_user']}@{mgmt_host}:{cfg['ssh_path']}"
    secret_map = {
        "password_file": f"{REMOTE_BACKUP}/secrets/{name}.pass",
        "ssh_key_file": f"{REMOTE_BACKUP}/secrets/{cfg.get('ssh_secret_name') or name}.key",
        "known_hosts_file": (
            f"{REMOTE_BACKUP}/secrets/{cfg.get('ssh_secret_name') or name}.known_hosts"
        ),
        "aws_access_key_file": f"{REMOTE_BACKUP}/secrets/{name}.access",
        "aws_secret_key_file": f"{REMOTE_BACKUP}/secrets/{name}.secret",
    }
    local_files = {
        "password_file": cfg.get("password_file"),
        "ssh_key_file": cfg.get("ssh_key_file"),
        "known_hosts_file": cfg.get("known_hosts_file"),
        "aws_access_key_file": cfg.get("aws_access_key_file"),
        "aws_secret_key_file": cfg.get("aws_secret_key_file"),
    }
    pushes = []
    for key, remote in secret_map.items():
        local = local_files.get(key)
        if local:
            runtime[key] = remote
            pushes.append((Path(local), remote))
    return runtime, pushes


def deploy_target(ctx, mgmt, name, cfg):
    runtime, pushes = _runtime_target_cfg(name, cfg)
    incus(
        [
            "exec",
            "-T",
            mgmt,
            "--",
            "install",
            "-d",
            "-m",
            "0700",
            "-o",
            "root",
            "-g",
            "root",
            REMOTE_BACKUP,
            f"{REMOTE_BACKUP}/targets",
            f"{REMOTE_BACKUP}/secrets",
        ],
        timeout=120,
    )
    for local, remote in pushes:
        _push(mgmt, local, remote)
    tmp = Path(tempfile.mkdtemp(prefix="atlas-dr-cfg-"))
    try:
        cfg_file = tmp / f"{name}.json"
        rt.save_target(cfg_file, runtime)
        _push(mgmt, cfg_file, f"{REMOTE_BACKUP}/targets/{name}.json")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def remote_target_init(mgmt, name):
    p = incus(
        [
            "exec",
            "-T",
            mgmt,
            "--",
            "/usr/local/sbin/homelab-backup",
            "target-init",
            name,
        ],
        timeout=900,
        check=False,
    )
    if p.returncode != 0:
        raise DrError(
            f"target initialization failed on {mgmt}: "
            f"{(p.stderr or p.stdout or '')[-2000:]}"
        )
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as exc:
        raise DrError(f"target-init returned invalid JSON: {p.stdout[-1000:]}") from exc


def remote_target_test(mgmt, name):
    p = incus(
        [
            "exec",
            "-T",
            mgmt,
            "--",
            "/usr/local/sbin/homelab-backup",
            "target-test",
            name,
        ],
        timeout=600,
        check=False,
    )
    if p.returncode != 0:
        raise DrError(
            f"target test failed on {mgmt}: {(p.stderr or p.stdout or '')[-2000:]}"
        )
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as exc:
        raise DrError(f"target-test returned invalid JSON: {p.stdout[-1000:]}") from exc


def operator_config_path(name):
    return BACKUP_SECRETS / f"{name}.json"


def load_operator_target(name):
    path = operator_config_path(name)
    cfg = rt.load_target(path, base=ROOT)
    rt.validate_target(cfg)
    return cfg


def resolve_primary_name(name=None):
    _ensure_backup_secrets_dir()
    if name and name != "primary":
        if operator_config_path(name).is_file():
            return name
        raise DrError(
            f"backup target {name!r} is not configured in secrets/backup; "
            "run dr:target:list or dr:target:add"
        )
    if name == "primary" and operator_config_path("primary").is_file():
        return "primary"
    primaries = []
    for path in sorted(BACKUP_SECRETS.glob("*.json")):
        try:
            cfg = rt.load_target(path, base=ROOT)
        except rt.TargetError:
            continue
        if cfg.get("role") == "primary":
            primaries.append(str(cfg.get("name")))
    if not primaries:
        raise DrError(
            "no primary backup target is configured in secrets/backup; run dr:target:add first"
        )
    if len(primaries) > 1:
        raise DrError(f"multiple primary targets configured: {sorted(primaries)}")
    return primaries[0]


def cmd_target_add(args):
    _ensure_backup_secrets_dir()
    name = args.name
    role = args.role
    kind = args.kind
    password = _ensure_password(name)
    cfg = {
        "format": rt.FORMAT,
        "name": name,
        "kind": kind,
        "role": role,
        "password_file": _rel(password),
    }
    key_pub = None
    if kind == "sftp":
        if not args.target_host or not args.path:
            raise DrError("sftp targets require --target-host and --path")
        key, pub = _ensure_ssh_key(name, args.ssh_key_file)
        kh = BACKUP_SECRETS / f"{name}.known_hosts"
        if args.known_hosts_file:
            _copy_secret_file(args.known_hosts_file, kh)
        else:
            _fetch_known_hosts(args.target_host, args.target_port, kh)
        cfg.update(
            {
                "repo": f"sftp:{args.target_user}@{args.target_host}:{args.path}",
                "ssh_key_file": _rel(key),
                "known_hosts_file": _rel(kh),
                "ssh_host": args.target_host,
                "ssh_port": int(args.target_port),
                "ssh_user": args.target_user,
                "ssh_path": args.path,
            }
        )
        if args.mgmt_target_host:
            cfg["mgmt_ssh_host"] = args.mgmt_target_host
        if args.mgmt_target_port:
            cfg["mgmt_ssh_port"] = int(args.mgmt_target_port)
        if args.ssh_secret_name:
            cfg["ssh_secret_name"] = args.ssh_secret_name
        key_pub = _ssh_public_key(pub)
    elif kind == "s3":
        for key_name in ("endpoint", "bucket", "access_key_file", "secret_key_file"):
            if not getattr(args, key_name):
                raise DrError(f"s3 targets require --{key_name.replace('_', '-')}")
        access = BACKUP_SECRETS / f"{name}.access"
        secret = BACKUP_SECRETS / f"{name}.secret"
        _copy_secret_file(args.access_key_file, access)
        _copy_secret_file(args.secret_key_file, secret)
        prefix = (args.prefix or "").strip("/")
        repo = f"s3:https://{args.endpoint}/{args.bucket}"
        if prefix:
            repo += f"/{prefix}"
        cfg.update(
            {
                "repo": repo,
                "aws_access_key_file": _rel(access),
                "aws_secret_key_file": _rel(secret),
                "aws_region": args.region,
                "aws_endpoint": args.endpoint,
                "s3_bucket": args.bucket,
                "s3_prefix": prefix,
            }
        )
    elif kind == "local":
        if not args.path:
            raise DrError("local targets require --path")
        if not Path(args.path).is_dir():
            raise DrError(f"local target directory does not exist: {args.path}")
        cfg.update(
            {
                "repo": str(Path(args.path).resolve()),
                "path": str(Path(args.path).resolve()),
            }
        )
    else:
        raise DrError(f"unsupported target kind: {kind}")

    rt.validate_target(cfg, check_files=False)
    cfg_path = operator_config_path(name)
    rt.save_target(cfg_path, cfg)
    resolved_cfg = rt.load_target(cfg_path, base=ROOT)
    result = {"status": "configured", "name": name, "kind": kind, "role": role}
    if key_pub:
        instructions = _target_instructions(name, resolved_cfg, key_pub)
        print(instructions, end="")
        result["target_setup_printed"] = True
    if args.host:
        with host_context(args.host, args.port) as ctx:
            deploy_target(ctx, args.mgmt, name, resolved_cfg)
            try:
                init = remote_target_init(args.mgmt, name)
                result["initialized"] = init
                result["status"] = "ready"
            except DrError as exc:
                result["status"] = "pending_target_setup"
                result["detail"] = str(exc)
                print(json.dumps(result, indent=2, sort_keys=True))
                return 1
    else:
        result["detail"] = (
            "operator config saved; run target add with --host to deploy to mgmt"
        )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def cmd_target_test(args):
    name = args.name
    cfg = load_operator_target(name)
    if args.host:
        with host_context(args.host, args.port) as ctx:
            deploy_target(ctx, args.mgmt, name, cfg)
            result = remote_target_test(args.mgmt, name)
    else:
        initialized, err = rt.repo_initialized(cfg)
        if not initialized:
            raise DrError(f"repository is not initialized for {name}: {err[-500:]}")
        result = {
            "status": "ok",
            "name": name,
            "kind": cfg.get("kind"),
            "role": cfg.get("role"),
            "snapshots": len(rt.snapshots(cfg)),
        }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def cmd_target_list(_args):
    _ensure_backup_secrets_dir()
    rows = []
    for path in sorted(BACKUP_SECRETS.glob("*.json")):
        try:
            cfg = rt.load_target(path, base=ROOT)
        except rt.TargetError as exc:
            rows.append({"file": path.name, "error": str(exc)})
            continue
        rows.append(
            {
                "name": cfg.get("name"),
                "kind": cfg.get("kind"),
                "role": cfg.get("role"),
                "repo": cfg.get("repo"),
            }
        )
    print(json.dumps({"targets": rows}, indent=2, sort_keys=True))
    return 0


def cmd_kit_backup(args):
    name = resolve_primary_name(args.name)
    cfg = load_operator_target(name)
    missing = [
        str(path)
        for path in (ROOT / "keys", ROOT / "secrets", ROOT / "site.env")
        if not path.exists()
    ]
    if missing:
        raise DrError(f"operator kit incomplete; missing: {missing}")
    args_restic = [
        "--no-cache",
        "backup",
        "--tag",
        "atlas-kit",
        "--host",
        "atlas-kit",
        str(ROOT / "keys"),
        str(ROOT / "secrets"),
        str(ROOT / "site.env"),
    ]
    p = rt.run_restic(cfg, args_restic, timeout=args.timeout)
    out = rt.decode_output(p)
    mirror_results = {}
    for path in sorted(BACKUP_SECRETS.glob("*.json")):
        try:
            mirror = rt.load_target(path, base=ROOT)
        except rt.TargetError:
            continue
        if mirror.get("role") != "mirror" or mirror.get("name") == name:
            continue
        mirror_results[str(mirror.get("name"))] = "copied"
        try:
            rt.copy_snapshots(cfg, mirror, timeout=args.timeout)
        except Exception as exc:
            mirror_results[str(mirror.get("name"))] = f"failed: {str(exc)[-500:]}"
            raise DrError(
                f"kit snapshot copied to {name}, but mirror "
                f"{mirror.get('name')} copy failed: {exc}"
            ) from exc
    print(
        json.dumps(
            {
                "status": "ok",
                "target": name,
                "snapshot": out.strip().splitlines()[-1] if out.strip() else "",
                "mirrors": mirror_results,
            },
            sort_keys=True,
        )
    )
    return 0


def cmd_rotate(args):
    src_name = resolve_primary_name(args.source)
    src = load_operator_target(src_name)
    path = Path(args.path)
    if not path.is_dir():
        raise DrError(f"rotated drive directory does not exist: {path}")
    dest = {
        "format": rt.FORMAT,
        "name": "rotated",
        "kind": "local",
        "role": "rotated",
        "repo": str(path.resolve()),
        "password_file": src["password_file"],
        "path": str(path.resolve()),
    }
    rt.validate_target(dest)
    initialized, _ = rt.repo_initialized(dest)
    if not initialized:
        rt.init_repo(dest, source_cfg=src)
    rt.copy_snapshots(src, dest, timeout=21600)
    snaps = rt.snapshots(dest)
    print(
        json.dumps(
            {
                "status": "ok",
                "source": src_name,
                "path": str(path.resolve()),
                "snapshots": len(snaps),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def cmd_prune(args):
    name = args.name
    cfg = load_operator_target(name)
    restic_args = [
        "forget",
        "--tag",
        "atlas-dr",
        "--group-by",
        "host,paths",
        "--keep-daily",
        str(args.keep_daily),
        "--keep-weekly",
        str(args.keep_weekly),
        "--keep-monthly",
        str(args.keep_monthly),
    ]
    if args.dry_run:
        restic_args.append("--dry-run")
    else:
        restic_args.append("--prune")
    p = rt.run_restic(cfg, restic_args, timeout=args.timeout)
    print(
        json.dumps(
            {
                "status": "ok",
                "target": name,
                "dry_run": bool(args.dry_run),
                "output": rt.decode_output(p).strip()[-2000:],
            },
            sort_keys=True,
        )
    )
    return 0


def cmd_list(args):
    name = args.from_name
    if name in (None, "primary"):
        name = resolve_primary_name(name)
    cfg = load_operator_target(name)
    snaps = rt.snapshots(cfg)
    runs = {}
    kit = []
    for snap in snaps:
        tags = snap.get("tags") or []
        if "atlas-kit" in tags:
            kit.append({"short_id": snap.get("short_id"), "time": snap.get("time")})
            continue
        if "atlas-dr" not in tags:
            continue
        run_id = next((t[4:] for t in tags if t.startswith("run:")), "unknown")
        entry = runs.setdefault(
            run_id,
            {"run_id": run_id, "time": snap.get("time"), "guests": {}, "volumes": {}},
        )
        if "platform" in tags:
            entry["platform"] = snap.get("short_id")
        for tag in tags:
            if tag.startswith("guest:"):
                entry["guests"][tag[6:]] = snap.get("short_id")
            if tag.startswith("volume:"):
                entry["volumes"][tag[7:]] = snap.get("short_id")
    print(
        json.dumps(
            {
                "target": name,
                "runs": sorted(runs.values(), key=lambda r: r["run_id"], reverse=True),
                "kit_snapshots": kit,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def cmd_restore(args):
    if args.repo:
        if not args.password_file:
            raise DrError("--repo requires --password-file")
        repo = Path(args.repo).resolve()
        if not repo.is_dir():
            raise DrError(f"backup repository directory does not exist: {repo}")
        password = Path(args.password_file).resolve()
        cfg = {
            "format": rt.FORMAT,
            "name": "adhoc",
            "kind": "local",
            "role": "rotated",
            "repo": str(repo),
            "password_file": str(password),
            "path": str(repo),
        }
        rt.validate_target(cfg)
    else:
        name = args.from_name
        if name in (None, "primary"):
            name = resolve_primary_name(name)
        cfg = load_operator_target(name)
    with contextlib.ExitStack() as stack:
        workdir = args.workdir
        if not workdir:
            tmp_root = ROOT / "out"
            tmp_root.mkdir(parents=True, exist_ok=True)
            workdir = stack.enter_context(
                tempfile.TemporaryDirectory(
                    prefix="atlas-dr-restore-", dir=str(tmp_root)
                )
            )
            os.chmod(workdir, 0o700)
        if args.file:
            if not args.guest or not args.out:
                raise DrError("--file requires --guest and --out")
            dr_restore.restore_file(
                cfg,
                args.guest,
                args.file,
                args.out,
                run=args.run,
                workdir=workdir,
            )
            return 0
        if not args.host:
            raise DrError("--host is required for guest or full restore")
        with host_context(args.host, args.port) as ctx:
            if args.guest:
                dr_restore.restore_guest(
                    cfg,
                    args.guest,
                    run=args.run,
                    replace=args.replace,
                    workdir=workdir,
                )
                return 0
            dr_restore.restore_full(
                cfg,
                str(ctx.host_cert),
                run=args.run,
                replace=args.replace,
                skip_verify=args.skip_verify,
                site_env_override=args.site_env,
                workdir=workdir,
            )
            return 0


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    target = sub.add_parser("target", help="manage backup targets")
    tsub = target.add_subparsers(dest="target_command", required=True)

    p = tsub.add_parser("add", help="configure a backup target")
    p.add_argument("--name", required=True)
    p.add_argument("--kind", choices=rt.KINDS, required=True)
    p.add_argument("--role", choices=rt.ROLES, default="primary")
    p.add_argument("--host", default=None, help="Atlas Incus API host")
    p.add_argument("--port", type=int, default=8443)
    p.add_argument("--mgmt", default="mgmt")
    p.add_argument("--target-host", default=None)
    p.add_argument("--target-user", default="backup")
    p.add_argument("--target-port", type=int, default=22)
    p.add_argument(
        "--mgmt-target-host",
        default=None,
        help="SSH host mgmt should use if it differs from the operator view (NAT/tests)",
    )
    p.add_argument("--mgmt-target-port", type=int, default=None)
    p.add_argument(
        "--ssh-secret-name",
        default=None,
        help="share another SFTP target's runtime key/known_hosts paths on mgmt",
    )
    p.add_argument("--path", default=None)
    p.add_argument("--ssh-key-file", default=None)
    p.add_argument("--known-hosts-file", default=None)
    p.add_argument("--endpoint", default=None)
    p.add_argument("--bucket", default=None)
    p.add_argument("--prefix", default="atlas")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--access-key-file", default=None)
    p.add_argument("--secret-key-file", default=None)
    p.set_defaults(func=cmd_target_add)

    p = tsub.add_parser("test", help="test a configured target")
    p.add_argument("--name", required=True)
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=8443)
    p.add_argument("--mgmt", default="mgmt")
    p.set_defaults(func=cmd_target_test)

    p = tsub.add_parser("list", help="list configured operator targets")
    p.set_defaults(func=cmd_target_list)

    kit = sub.add_parser("kit", help="operator recovery kit")
    ksub = kit.add_subparsers(dest="kit_command", required=True)
    p = ksub.add_parser("backup", help="snapshot the operator kit into the repo")
    p.add_argument("--name", default="primary")
    p.add_argument("--timeout", type=int, default=3600)
    p.set_defaults(func=cmd_kit_backup)

    p = sub.add_parser("rotate", help="copy snapshots to a rotated local drive")
    p.add_argument("--path", required=True)
    p.add_argument("--from", dest="source", default="primary")
    p.set_defaults(func=cmd_rotate)

    p = sub.add_parser("prune", help="apply retention to a repository")
    p.add_argument("--name", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--keep-daily", type=int, default=7)
    p.add_argument("--keep-weekly", type=int, default=4)
    p.add_argument("--keep-monthly", type=int, default=12)
    p.add_argument("--timeout", type=int, default=7200)
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("list", help="list snapshots in a target repository")
    p.add_argument("--from", dest="from_name", default="primary")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("restore", help="restore the full system, a guest, or files")
    p.add_argument("--host", default=None, help="Atlas Incus API host")
    p.add_argument("--port", type=int, default=8443)
    p.add_argument("--from", dest="from_name", default="primary")
    p.add_argument(
        "--repo",
        default=None,
        help="restore directly from a local restic repository (e.g. rotated drive)",
    )
    p.add_argument(
        "--password-file",
        default=None,
        help="restic password file for --repo",
    )
    p.add_argument("--run", default="latest")
    p.add_argument("--replace", action="store_true")
    p.add_argument("--skip-verify", action="store_true")
    p.add_argument("--site-env", default=None)
    p.add_argument("--guest", default=None)
    p.add_argument("--file", default=None)
    p.add_argument("--out", default=None)
    p.add_argument("--workdir", default=None)
    p.set_defaults(func=cmd_restore)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except (DrError, rt.TargetError, dr_restore.RestoreError) as exc:
        log(f"{args.command} failed: {exc}")
        return 1
    except subprocess.CalledProcessError as exc:
        log(f"{args.command} failed: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
