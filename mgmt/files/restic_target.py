"""Shared restic target configuration and execution helpers.

Target configs are JSON files stored under /etc/homelab/backup/targets on the
management guest and under secrets/backup/ in the operator checkout. Secret
material (restic password, SSH key, S3 credentials) lives in separate 0600
files and is only referenced by path; this module never logs that material.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import threading
from pathlib import Path

FORMAT = "atlas-dr-target/1"
KINDS = ("sftp", "s3", "local")
ROLES = ("primary", "mirror", "rotated")


class TargetError(RuntimeError):
    pass


def _require_file(path, label):
    p = Path(path)
    if not p.is_file():
        raise TargetError(f"{label} file is missing: {p}")
    return p


def load_target(path, *, base=None):
    """Load and validate a target JSON file.

    Relative secret paths in operator configs are resolved against *base*.
    Management guest configs use absolute paths.
    """
    path = Path(path)
    try:
        cfg = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise TargetError(f"cannot read target config {path}: {exc}") from exc
    if not isinstance(cfg, dict):
        raise TargetError(f"invalid target config {path}: not an object")
    if cfg.get("format") != FORMAT:
        raise TargetError(f"unsupported target config format: {cfg.get('format')!r}")
    if cfg.get("kind") not in KINDS:
        raise TargetError(f"unsupported target kind: {cfg.get('kind')!r}")
    if cfg.get("role") not in ROLES:
        raise TargetError(f"unsupported target role: {cfg.get('role')!r}")
    if not cfg.get("name"):
        raise TargetError("target config is missing name")
    if not cfg.get("repo"):
        raise TargetError("target config is missing repo")
    for key in (
        "password_file",
        "ssh_key_file",
        "known_hosts_file",
        "aws_access_key_file",
        "aws_secret_key_file",
    ):
        value = cfg.get(key)
        if value and base is not None and not os.path.isabs(str(value)):
            cfg[key] = str((Path(base) / value).resolve())
    return cfg


def save_target(path, cfg):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def validate_target(cfg, *, check_files=True):
    if cfg.get("kind") == "sftp":
        for key, label in (
            ("password_file", "restic password"),
            ("ssh_key_file", "SSH private key"),
            ("known_hosts_file", "SSH known_hosts"),
        ):
            value = cfg.get(key)
            if not value:
                raise TargetError(f"sftp target {cfg.get('name')} is missing {key}")
            if check_files:
                _require_file(value, label)
        if not str(cfg.get("repo", "")).startswith("sftp:"):
            raise TargetError(f"sftp target {cfg.get('name')} has invalid repo URL")
        if not cfg.get("ssh_host") or not cfg.get("ssh_user"):
            raise TargetError(
                f"sftp target {cfg.get('name')} is missing ssh_host/ssh_user"
            )
    elif cfg.get("kind") == "s3":
        if not str(cfg.get("repo", "")).startswith("s3:"):
            raise TargetError(f"s3 target {cfg.get('name')} has invalid repo URL")
        for key, label in (
            ("password_file", "restic password"),
            ("aws_access_key_file", "AWS access key"),
            ("aws_secret_key_file", "AWS secret key"),
        ):
            value = cfg.get(key)
            if not value:
                raise TargetError(f"s3 target {cfg.get('name')} is missing {key}")
            if check_files:
                _require_file(value, label)
    elif cfg.get("kind") == "local":
        if not cfg.get("password_file"):
            raise TargetError(
                f"local target {cfg.get('name')} is missing password_file"
            )
        if check_files:
            _require_file(cfg["password_file"], "restic password")
        if not os.path.isabs(str(cfg.get("repo", ""))):
            raise TargetError(f"local target {cfg.get('name')} needs an absolute path")
    return cfg


def _s3_credentials(cfg):
    access = Path(cfg["aws_access_key_file"]).read_text().strip()
    secret = Path(cfg["aws_secret_key_file"]).read_text().strip()
    if not access or not secret:
        raise TargetError(f"empty S3 credentials for target {cfg.get('name')}")
    return access, secret


def target_env(cfg):
    """Return the environment for a restic command against this target."""
    env = os.environ.copy()
    env["RESTIC_REPOSITORY"] = str(cfg["repo"])
    env["RESTIC_PASSWORD_FILE"] = str(cfg["password_file"])
    if cfg.get("kind") == "s3":
        access, secret = _s3_credentials(cfg)
        env["AWS_ACCESS_KEY_ID"] = access
        env["AWS_SECRET_ACCESS_KEY"] = secret
        if cfg.get("aws_region"):
            env["AWS_DEFAULT_REGION"] = str(cfg["aws_region"])
        if cfg.get("aws_endpoint"):
            # restic's s3 backend reads the endpoint from the repository URL,
            # but some MinIO-compatible setups also honor AWS_ENDPOINT_URL.
            env["AWS_ENDPOINT_URL"] = str(cfg["aws_endpoint"])
    return env


def target_global_args(cfg):
    """Return global restic flags needed for this target."""
    if cfg.get("kind") != "sftp":
        return []
    key = str(cfg["ssh_key_file"])
    known = str(cfg["known_hosts_file"])
    port = str(cfg.get("ssh_port") or 22)
    args = (
        f"-i {key} -o IdentitiesOnly=yes -o BatchMode=yes "
        f"-o UserKnownHostsFile={known} -o StrictHostKeyChecking=yes "
        f"-o ConnectTimeout=15 -o ServerAliveInterval=30 -p {port}"
    )
    if any(ch.isspace() for ch in (key + known)):
        raise TargetError("SSH key/known_hosts paths must not contain whitespace")
    return ["-o", f"sftp.args={args}"]


def restic_cmd(cfg, args, *, extra_global=None):
    return ["restic"] + list(extra_global or []) + target_global_args(cfg) + list(args)


def run_restic(
    cfg,
    args,
    *,
    input_bytes=None,
    timeout=3600,
    check=True,
    capture=True,
    extra_global=None,
    extra_env=None,
):
    cmd = restic_cmd(cfg, args, extra_global=extra_global)
    env = target_env(cfg)
    if extra_env:
        env.update(extra_env)
    try:
        p = subprocess.run(
            cmd,
            env=env,
            input=input_bytes,
            check=False,
            capture_output=capture,
            text=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise TargetError(
            f"restic command timed out after {timeout}s: {' '.join(cmd)}"
        ) from exc
    if check and p.returncode != 0:
        err = (p.stderr or b"").decode(errors="replace")[-2000:]
        raise TargetError(
            f"restic command failed ({p.returncode}): {' '.join(cmd)}\n{err}"
        )
    return p


def run_restic_stream(
    cfg,
    args,
    *,
    timeout=3600,
    check=True,
    extra_global=None,
    extra_env=None,
    on_json=None,
):
    """Run restic while streaming its JSON stdout lines to a callback."""
    cmd = restic_cmd(cfg, args, extra_global=extra_global)
    env = target_env(cfg)
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise TargetError(f"failed to start restic: {exc}") from exc
    stdout_chunks = []
    stderr_chunks = []

    def read_stdout():
        for line in iter(proc.stdout.readline, b""):
            stdout_chunks.append(line)
            if on_json is None:
                continue
            text = line.decode(errors="replace").strip()
            if not text.startswith("{"):
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            with contextlib.suppress(Exception):
                on_json(obj)

    def read_stderr():
        stderr_chunks.extend(iter(proc.stderr.readline, b""))

    t_out = threading.Thread(target=read_stdout, daemon=True)
    t_err = threading.Thread(target=read_stderr, daemon=True)
    t_out.start()
    t_err.start()
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.wait()
        t_out.join(timeout=5)
        t_err.join(timeout=5)
        raise TargetError(
            f"restic command timed out after {timeout}s: {' '.join(cmd)}"
        ) from exc
    t_out.join()
    t_err.join()
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()
    stdout = b"".join(stdout_chunks)
    stderr = b"".join(stderr_chunks)
    result = subprocess.CompletedProcess(cmd, returncode, stdout, stderr)
    if check and returncode != 0:
        err = stderr.decode(errors="replace")[-2000:]
        raise TargetError(
            f"restic command failed ({returncode}): {' '.join(cmd)}\n{err}"
        )
    return result


def decode_output(p):
    if p is None:
        return ""
    return (p.stdout or b"").decode(errors="replace")


def repo_initialized(cfg):
    p = run_restic(cfg, ["cat", "config"], check=False, timeout=120)
    if p.returncode == 0:
        return True, ""
    err = (p.stderr or b"").decode(errors="replace").strip()
    if p.returncode == 10 or "repository does not exist" in err.lower():
        return False, err
    raise TargetError(
        f"cannot open restic repository for target {cfg.get('name')}: {err[-1000:]}"
    )


def snapshots(cfg, host=None):
    args = ["snapshots", "--json"]
    if host:
        args += ["--host", host]
    p = run_restic(cfg, args, timeout=300)
    try:
        data = json.loads(decode_output(p) or "[]")
    except json.JSONDecodeError as exc:
        raise TargetError("restic snapshots returned invalid JSON") from exc
    return data if isinstance(data, list) else []


def copy_snapshots(src_cfg, dest_cfg, *, host=None, timeout=21600):
    """Copy snapshots from src repo to an initialized dest repo."""
    src_args = target_global_args(src_cfg)
    dest_args = target_global_args(dest_cfg)
    if src_args and dest_args and src_args != dest_args:
        raise TargetError(
            "copy between two sftp targets with different SSH settings is unsupported"
        )
    # run_restic already applies destination global args. Only pass the source
    # args explicitly when the destination is not SFTP.
    extra_global = src_args if (src_args and not dest_args) else None
    args = [
        "copy",
        "--from-repo",
        str(src_cfg["repo"]),
        "--from-password-file",
        str(src_cfg["password_file"]),
    ]
    if host:
        args += ["--host", host]
    p = run_restic(
        dest_cfg,
        args,
        timeout=timeout,
        extra_global=extra_global,
    )
    return p


def init_repo(dest_cfg, *, source_cfg=None):
    args = ["init"]
    dest_args = target_global_args(dest_cfg)
    extra_global = None
    if source_cfg is not None:
        if (
            dest_cfg.get("kind") == "sftp"
            and source_cfg.get("kind") == "sftp"
            and dest_args != target_global_args(source_cfg)
        ):
            raise TargetError(
                "cannot initialize an sftp mirror from a primary with different SSH settings"
            )
        if source_cfg.get("kind") == "s3":
            # restic can only use one set of S3 credentials per invocation.
            source_cfg = None
        else:
            args += [
                "--from-repo",
                str(source_cfg["repo"]),
                "--from-password-file",
                str(source_cfg["password_file"]),
                "--copy-chunker-params",
            ]
            if not dest_args:
                extra_global = target_global_args(source_cfg)
    return run_restic(
        dest_cfg,
        args,
        timeout=600,
        extra_global=extra_global,
    )
