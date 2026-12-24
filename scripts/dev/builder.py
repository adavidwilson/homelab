#!/usr/bin/env python3
"""Ephemeral Debian 13 builder VM lifecycle over rootless SSH + QEMU/KVM.

State and SSH keys live on the invoking client under
~/.local/state/homelab/builder (0600/0700). The remote host only stores the
VM disk, seed image, pid/log files and a cached cloud image; no root, bridges
or tap devices are needed (QEMU user networking + hostfwd on host loopback).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from capabilities import print_report, probe_builder_host
from common import (
    ROOT,
    builder_state_dir,
    eprint,
    load_versions_env,
    run,
    toolchain_hash,
)
from fatseed import build_cloud_init_seed
from host import Host, HostError

STATE_VERSION = 1
DEFAULT_CPUS = 8
DEFAULT_MEMORY_GB = 24
DEFAULT_DISK_GB = 200
GUEST_USER = "builder"
GUEST_WORKDIR = "/home/builder/homelab"
REMOTE_DIR_REL = ".local/state/homelab/builder-vm"
REMOTE_CACHE_REL = ".cache/homelab/images"


class BuilderError(RuntimeError):
    pass


def state_file() -> Path:
    return builder_state_dir() / "state.json"


def load_state() -> dict | None:
    path = state_file()
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise BuilderError(f"cannot read builder state {path}: {exc}") from exc


def save_state(state: dict) -> None:
    directory = builder_state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = state_file()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def clear_local_state() -> None:
    directory = builder_state_dir()
    if directory.exists():
        shutil.rmtree(directory)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def remote_paths(remote_home: str) -> dict[str, str]:
    base = remote_home.rstrip("/")
    state_dir = f"{base}/{REMOTE_DIR_REL}"
    cache_dir = f"{base}/{REMOTE_CACHE_REL}"
    return {
        "home": base,
        "state_dir": state_dir,
        "cache_dir": cache_dir,
        "disk": f"{state_dir}/disk.qcow2",
        "seed": f"{state_dir}/seed.img",
        "pidfile": f"{state_dir}/vm.pid",
        "serial": f"{state_dir}/serial.log",
        "connection": f"{state_dir}/connection.env",
    }


def guest_ssh_argv(
    state: dict,
    command: list[str],
    *,
    tty: bool = False,
) -> list[str]:
    host_target = state.get("host", "local")
    port = state.get("guest_port")
    key_path = state.get("key_path")
    if not port or not key_path:
        raise BuilderError("builder state is missing connection details")
    argv = [
        "ssh",
        "-i",
        str(key_path),
        "-p",
        str(port),
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=15",
    ]
    if host_target != "local":
        argv += ["-J", host_target]
    if tty:
        argv.append("-t")
    argv.append(f"{state.get('guest_user', GUEST_USER)}@127.0.0.1")
    if command:
        # OpenSSH joins remote command arguments with spaces before the remote
        # shell parses them; join with shell quoting ourselves so commands
        # containing spaces/quotes/&& survive intact.
        argv.append(shlex.join(command))
    return argv


def guest_run(
    state: dict,
    command: str,
    *,
    timeout: float | None = 120,
    check: bool = True,
    stream: bool = False,
    tty: bool = False,
) -> subprocess.CompletedProcess:
    argv = guest_ssh_argv(state, ["bash", "-lc", command], tty=tty)
    proc = subprocess.run(
        argv,
        capture_output=not stream,
        check=False,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        if stream:
            raise BuilderError(f"guest command failed (rc={proc.returncode})")
        err = (proc.stderr or b"").decode(errors="replace").strip()
        raise BuilderError(
            f"guest command failed (rc={proc.returncode}): {err[-2000:]}"
        )
    return proc


def guest_run_script(
    state: dict,
    script: str,
    *,
    timeout: float | None = 120,
    check: bool = True,
) -> subprocess.CompletedProcess:
    argv = guest_ssh_argv(state, ["bash", "-s"])
    proc = subprocess.run(
        argv,
        input=("set -euo pipefail\n" + script + "\n").encode(),
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        err = (proc.stderr or b"").decode(errors="replace").strip()
        raise BuilderError(f"guest script failed (rc={proc.returncode}): {err[-2000:]}")
    return proc


def guest_capture(state: dict, command: str, *, timeout: float | None = 120) -> str:
    proc = guest_run(state, command, timeout=timeout)
    return (proc.stdout or b"").decode(errors="replace")


def durable_manifest(state: dict) -> dict[str, object]:
    """List durable files on the builder with a digest of path/size/mtime."""
    script = r"""
cd /home/builder/homelab 2>/dev/null || exit 0
for d in out keys; do
  [ -e "$d" ] || continue
  find "$d" \( -path out/cache -o -path out/src -o -path out/test-e2e \) -prune -o -type f -printf '%p\t%s\t%T@\n'
done
"""
    proc = guest_run_script(state, script, timeout=120)
    entries: list[dict[str, object]] = []
    digest_lines: list[str] = []
    for line in (proc.stdout or b"").decode(errors="replace").splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            raise BuilderError(f"unexpected durable manifest line: {line!r}")
        path, size_s, mtime_s = parts
        entries.append({"path": path, "size": int(size_s), "mtime": float(mtime_s)})
        digest_lines.append(f"{path}\t{size_s}\t{mtime_s}")
    digest_lines.sort()
    digest = (
        hashlib.sha256("\n".join(digest_lines).encode()).hexdigest()
        if digest_lines
        else "none"
    )
    return {
        "digest": digest,
        "files": len(entries),
        "bytes": sum(int(e["size"]) for e in entries),
        "entries": entries,
    }


def durable_digest(state: dict) -> dict[str, object]:
    manifest = durable_manifest(state)
    return {
        "digest": manifest["digest"],
        "files": manifest["files"],
        "bytes": manifest["bytes"],
    }


def _changed_durable_paths(
    root: Path, entries: list[dict[str, object]]
) -> list[dict[str, object]]:
    changed: list[dict[str, object]] = []
    for entry in entries:
        local = root / str(entry["path"])
        if not local.is_file():
            changed.append(entry)
            continue
        st = local.stat()
        if st.st_size != int(entry["size"]) or int(st.st_mtime) != int(
            float(entry["mtime"])
        ):
            changed.append(entry)
    return changed


def trim_guest(state: dict) -> None:
    """Drop guest page cache so free pages can be reclaimed by the host."""
    try:
        guest_run(
            state,
            "sync; sudo -n sh -c 'echo 3 > /proc/sys/vm/drop_caches'",
            check=False,
            timeout=60,
        )
    except (BuilderError, subprocess.TimeoutExpired, OSError):
        pass


def sync_durable(state: dict, *, quiet: bool = False) -> dict[str, object]:
    manifest = durable_manifest(state)
    entries = list(manifest["entries"])
    root = ROOT
    transferred: list[dict[str, object]] = []
    if entries:
        transferred = _changed_durable_paths(root, entries)
        if transferred:
            use_zstd = shutil.which("zstd") is not None
            tar_cmd = "tar --sparse --no-recursion -cf - -- \\"
            if use_zstd:
                tar_cmd += " | zstd -1 -c"
            lines = ["cd /home/builder/homelab", tar_cmd]
            lines.append(
                "  " + " \\\n  ".join(shlex.quote(str(e["path"])) for e in transferred)
            )
            script = "\n".join(lines) + "\n"
            argv = guest_ssh_argv(state, ["bash", "-s"])
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(script.encode())
            proc.stdin.close()
            if use_zstd:
                extract_cmd = (
                    f"zstd -d -c | tar --sparse -C {shlex.quote(str(root))} -xf -"
                )
            else:
                extract_cmd = f"tar --sparse -C {shlex.quote(str(root))} -xf -"
            extract = subprocess.run(
                ["bash", "-c", extract_cmd],
                stdin=proc.stdout,
                capture_output=True,
                check=False,
            )
            proc.stdout.close()
            ssh_err = proc.stderr.read() if proc.stderr else b""
            ssh_rc = proc.wait()
            if ssh_rc != 0:
                raise BuilderError(
                    "failed to stream durable outputs from builder: "
                    + ssh_err.decode(errors="replace").strip()[-1000:]
                )
            if extract.returncode != 0:
                raise BuilderError(
                    "failed to extract durable outputs: "
                    + (extract.stderr or b"").decode(errors="replace").strip()[-1000:]
                )
        if not quiet:
            if transferred:
                delta_bytes = sum(int(e["size"]) for e in transferred)
                print(
                    f"synced durable outputs from builder: {len(transferred)} changed of "
                    f"{manifest['files']} files ({delta_bytes / 1048576:.1f} MiB transferred; "
                    "out/, keys/; excludes out/cache, out/src, out/test-e2e)"
                )
            else:
                print(
                    f"durable outputs already up to date ({manifest['files']} files, "
                    f"{int(manifest['bytes']) / 1048576:.1f} MiB)"
                )
    elif not quiet:
        print("builder has no durable outputs yet (out/, keys/)")
    state["last_sync"] = {
        "digest": manifest["digest"],
        "files": manifest["files"],
        "bytes": manifest["bytes"],
        "at": _now(),
    }
    save_state(state)
    trim_guest(state)
    return {
        "digest": manifest["digest"],
        "files": manifest["files"],
        "bytes": manifest["bytes"],
        "transferred": len(transferred),
    }


def push_repo(state: dict) -> None:
    """Push the client working tree (plus local keys/secrets/site.env) to the guest."""
    root = ROOT
    excludes = [
        "./.git",
        "./out",
        "./.mise",
        "./.ruff_cache",
        "./.ansible",
        "./.yamllint-cache",
        "./tofu/.terraform",
        "./.terraform",
    ]
    argv = ["tar", "-C", str(root), "-cf", "-"]
    for pattern in excludes:
        argv += ["--exclude", pattern]
    argv += ["--exclude=*/__pycache__", "--exclude=*.pyc", "."]
    tar_proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert tar_proc.stdout is not None
    ssh_argv = guest_ssh_argv(
        state,
        [
            "bash",
            "-lc",
            "mkdir -p /home/builder/homelab && tar -C /home/builder/homelab -xf -",
        ],
    )
    ssh_proc = subprocess.Popen(
        ssh_argv, stdin=tar_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    tar_proc.stdout.close()
    _, ssh_err = ssh_proc.communicate()
    tar_err = tar_proc.stderr.read() if tar_proc.stderr else b""
    tar_rc = tar_proc.wait()
    if tar_rc != 0:
        raise BuilderError(
            "local tar failed: " + tar_err.decode(errors="replace").strip()[-1000:]
        )
    if ssh_proc.returncode != 0:
        raise BuilderError(
            "failed to push repo to builder: "
            + ssh_err.decode(errors="replace").strip()[-1000:]
        )


def _validate_pubkey(line: str) -> str:
    text = line.strip()
    if not text or text.startswith("#"):
        raise BuilderError("empty or comment public key")
    parts = text.split()
    if len(parts) < 2 or not (
        parts[0].startswith("ssh-")
        or parts[0].startswith("ecdsa-")
        or parts[0].startswith("sk-ssh-")
    ):
        raise BuilderError(f"not an SSH public key: {text[:60]!r}")
    return text


def _authorized_keys(
    args: argparse.Namespace, host: Host, remote_home: str
) -> list[str]:
    keys: list[str] = []
    for path_str in args.authorize_key or []:
        path = Path(path_str).expanduser()
        if not path.is_file():
            raise BuilderError(f"--authorize-key file not found: {path}")
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                keys.append(_validate_pubkey(line))
    for raw in args.authorize_pubkey or []:
        keys.append(_validate_pubkey(raw))
    if args.authorize_host_keys:
        script = r"""
for f in "$HOME"/.ssh/id_ed25519.pub "$HOME"/.ssh/id_ecdsa.pub "$HOME"/.ssh/id_rsa.pub; do
  if [ -r "$f" ]; then
    while IFS= read -r line; do
      [ -n "$line" ] || continue
      printf 'KEY=%s\n' "$line"
    done <"$f"
  fi
done
"""
        try:
            out = host.run_capture(script, timeout=20)
        except HostError:
            out = ""
        for line in out.splitlines():
            if line.startswith("KEY="):
                try:
                    keys.append(_validate_pubkey(line[4:]))
                except BuilderError:
                    pass
        if not keys:
            eprint(
                "WARN: --authorize-host-keys requested but the host user has no "
                "~/.ssh/id_{ed25519,ecdsa,rsa}.pub key"
            )
    seen: set[str] = set()
    unique: list[str] = []
    for key in keys:
        if key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def _cloud_init_user_data(keys: list[str]) -> str:
    lines = [
        "#cloud-config",
        "hostname: homelab-builder",
        "manage_etc_hosts: true",
        "ssh_pwauth: false",
        "disable_root: true",
        "growpart:",
        "  mode: auto",
        '  devices: ["/"]',
        "resize_rootfs: true",
        "users:",
        "  - name: builder",
        "    gecos: Homelab builder",
        "    groups: [adm, sudo]",
        '    sudo: "ALL=(ALL) NOPASSWD:ALL"',
        "    shell: /bin/bash",
        "    lock_passwd: true",
        "    ssh_authorized_keys:",
    ]
    for key in keys:
        lines.append("      - " + json.dumps(key))
    return "\n".join(lines) + "\n"


def _cloud_init_meta_data() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"instance-id: homelab-builder-{stamp}\nlocal-hostname: homelab-builder\n"


def _remote_create_script(
    paths: dict[str, str],
    *,
    image_url: str,
    image_sha512: str,
    image_version: str,
    cpus: int,
    memory_gb: int,
    disk_gb: int,
    requested_port: int,
) -> str:
    return f"""
STATE_DIR={shlex.quote(paths["state_dir"])}
CACHE_DIR={shlex.quote(paths["cache_dir"])}
DISK={shlex.quote(paths["disk"])}
SEED={shlex.quote(paths["seed"])}
PIDFILE={shlex.quote(paths["pidfile"])}
SERIAL={shlex.quote(paths["serial"])}
CONN={shlex.quote(paths["connection"])}
BASE={shlex.quote(paths["cache_dir"] + "/debian-13-genericcloud-amd64-{image_version}.qcow2")}
IMAGE_URL={shlex.quote(image_url)}
IMAGE_SHA512={shlex.quote(image_sha512)}
if [ -e "$DISK" ] || [ -e "$PIDFILE" ]; then
  echo "ERROR: remote builder state already exists under $STATE_DIR; run builder:destroy --force (or remove it manually)" >&2
  exit 1
fi
mkdir -p "$CACHE_DIR" "$STATE_DIR"
if ! {{
  [ -f "$BASE" ] && printf '%s  %s\\n' "$IMAGE_SHA512" "$BASE" | sha512sum -c - >/dev/null 2>&1
}}; then
  echo "== downloading Debian 13 cloud image ({image_version})"
  rm -f "$BASE.part"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 --retry-delay 2 -o "$BASE.part" "$IMAGE_URL"
  else
    wget -qO "$BASE.part" "$IMAGE_URL"
  fi
  printf '%s  %s\\n' "$IMAGE_SHA512" "$BASE.part" | sha512sum -c - >/dev/null
  mv -f "$BASE.part" "$BASE"
fi
echo "== creating {disk_gb} GiB qcow2 overlay"
qemu-img create -f qcow2 -F qcow2 -b "$BASE" "$DISK" >/dev/null
qemu-img resize "$DISK" {disk_gb}G >/dev/null
PORT={requested_port}
if [ "$PORT" = "0" ]; then
  if command -v ss >/dev/null 2>&1; then
    for p in $(seq 2300 2399); do
      if ! ss -ltn "sport = :$p" 2>/dev/null | grep -q LISTEN; then PORT="$p"; break; fi
    done
  fi
  [ -n "$PORT" ] || PORT=2222
fi
if command -v ss >/dev/null 2>&1 && ss -ltn "sport = :$PORT" 2>/dev/null | grep -q LISTEN; then
  echo "ERROR: host loopback port $PORT is already in use; pass --ssh-port 0 or another port" >&2
  exit 1
fi
echo "== starting QEMU (cpus={cpus}, memory={memory_gb}G, hostfwd 127.0.0.1:$PORT)"
qemu-system-x86_64 \\
  -name homelab-builder \\
  -machine q35,accel=kvm \\
  -cpu host \\
  -smp {cpus} \\
  -m {memory_gb}G \\
  -drive "file=$DISK,if=virtio,format=qcow2,cache=writeback" \\
  -drive "file=$SEED,if=virtio,format=raw,readonly=on" \\
  -netdev "user,id=net0,hostfwd=tcp:127.0.0.1:$PORT-:22" \\
  -device virtio-net-pci,netdev=net0 \\
  -device virtio-balloon-pci,free-page-reporting=on \\
  -object rng-random,filename=/dev/urandom,id=rng0 \\
  -device virtio-rng-pci,rng=rng0 \\
  -display none \\
  -serial "file:$SERIAL" \\
  -monitor none \\
  -pidfile "$PIDFILE" \\
  -daemonize
PID="$(cat "$PIDFILE")"
{{
  echo "PORT=$PORT"
  echo "PID=$PID"
  echo "DISK=$DISK"
  echo "SEED=$SEED"
}} >"$CONN"
echo "== VM started (pid $PID, ssh port $PORT)"
"""


def _parse_connection(text: str) -> dict[str, str]:
    data: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip()
    return data


def _wait_for_ssh(state: dict, timeout: float) -> None:
    start = time.monotonic()
    last_note = 0.0
    while True:
        elapsed = time.monotonic() - start
        try:
            proc = subprocess.run(
                guest_ssh_argv(state, ["true"]),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                print(f"== guest SSH ready after {elapsed:.1f}s")
                return
        except subprocess.TimeoutExpired:
            pass
        if elapsed > timeout:
            raise BuilderError(
                f"timed out after {timeout:.0f}s waiting for guest SSH; "
                "VM left running for inspection (builder:ssh / builder:destroy --force)"
            )
        if elapsed - last_note >= 15:
            print(f"== waiting for guest SSH ({elapsed:.0f}s elapsed)", flush=True)
            last_note = elapsed
        time.sleep(3)


def _upload_toolchain(state: dict) -> None:
    argv = ["tar", "-C", str(ROOT), "-cf", "-", "env/toolchain"]
    tar_proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert tar_proc.stdout is not None
    ssh_argv = guest_ssh_argv(
        state,
        [
            "bash",
            "-lc",
            "mkdir -p /home/builder/homelab-bootstrap && tar -C /home/builder/homelab-bootstrap -xf -",
        ],
    )
    ssh_proc = subprocess.Popen(
        ssh_argv, stdin=tar_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    tar_proc.stdout.close()
    _, ssh_err = ssh_proc.communicate()
    tar_rc = tar_proc.wait()
    if tar_rc != 0 or ssh_proc.returncode != 0:
        raise BuilderError(
            "failed to upload toolchain definition: "
            + ssh_err.decode(errors="replace").strip()[-1000:]
        )


def _provision_guest(state: dict) -> None:
    _upload_toolchain(state)
    token_hash = toolchain_hash()
    cmd = (
        "cd /home/builder/homelab-bootstrap && "
        f"sudo -n env HOMELAB_TOOLCHAIN_HASH={shlex.quote(token_hash)} "
        "bash env/toolchain/provision-debian.sh builder"
    )
    print("== provisioning builder toolchain (this takes several minutes)")
    argv = guest_ssh_argv(state, ["bash", "-lc", cmd])
    proc = subprocess.run(argv, check=False)
    if proc.returncode != 0:
        raise BuilderError(
            f"builder provisioning failed (rc={proc.returncode}); "
            "VM left running for inspection (bin/mise run builder:ssh)"
        )
    out = guest_capture(
        state,
        "test -f /opt/homelab/toolchain-profile && cat /opt/homelab/toolchain-profile && "
        ". /etc/profile.d/homelab-toolchain.sh && "
        "go version && tofu version | head -n1 && "
        "shellcheck --version | awk '/version:/ {print \"shellcheck \" $2}' && "
        "shfmt --version && ruff --version && yamllint --version && "
        "ansible-lint --version | head -n1 && markdownlint-cli2 --version && "
        "python3 -c 'import requests, yaml' && mkosi --version && "
        "(sudo -n modprobe kvm_intel 2>/dev/null || sudo -n modprobe kvm_amd 2>/dev/null || true) && "
        "test -r /dev/kvm && test -w /dev/kvm && echo nested-kvm-ok",
        timeout=180,
    )
    print(out.strip())
    if "nested-kvm-ok" not in out:
        raise BuilderError(
            "nested /dev/kvm is not available to the builder user inside the VM; "
            "ensure host nested virtualization is enabled and the VM exposes it"
        )


def create(args: argparse.Namespace) -> int:
    if load_state() is not None:
        eprint(
            "ERROR: a builder is already registered on this client; "
            "run `bin/mise run builder:status` or `builder:destroy` first"
        )
        return 1
    target = args.host or os.environ.get("HOMELAB_BUILDER_HOST") or "local"
    report = probe_builder_host(
        target,
        cpus=args.cpus,
        memory_gb=args.memory_gb,
        disk_gb=args.disk_gb,
    )
    if not report.ok:
        print_report(report)
        eprint("\nERROR: builder host preflight failed; fix the items above and retry.")
        return 1
    print_report(report)

    host = Host(target)
    remote_home = report.facts.get("home")
    if not remote_home:
        eprint("ERROR: could not determine the remote user's home directory")
        return 1
    paths = remote_paths(remote_home)
    versions = load_versions_env()

    state_dir = builder_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    key_path = state_dir / "id_ed25519"
    if key_path.exists():
        key_path.unlink()
    pub_path = state_dir / "id_ed25519.pub"
    if pub_path.exists():
        pub_path.unlink()
    print("== generating per-builder SSH key (0600)")
    keygen = run(
        [
            "ssh-keygen",
            "-q",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            "homelab-builder",
            "-f",
            str(key_path),
        ]
    )
    if keygen.returncode != 0:
        eprint("ERROR: ssh-keygen failed: " + (keygen.stderr or b"").decode())
        return 1
    os.chmod(key_path, 0o600)
    os.chmod(pub_path, 0o644)
    client_pub = pub_path.read_text().strip()

    keys = [client_pub]
    try:
        keys += _authorized_keys(args, host, remote_home)
    except BuilderError as exc:
        eprint(f"ERROR: {exc}")
        return 1
    # Dedupe again including client key.
    seen: set[str] = set()
    unique_keys: list[str] = []
    for key in keys:
        if key not in seen:
            seen.add(key)
            unique_keys.append(key)

    seed = build_cloud_init_seed(
        _cloud_init_user_data(unique_keys),
        _cloud_init_meta_data(),
    )
    print(f"== uploading cloud-init seed ({len(seed)} bytes) to {target}")
    try:
        host.run_script(f"mkdir -p {shlex.quote(paths['state_dir'])}", timeout=30)
        host.put_bytes(seed, paths["seed"], mode=0o600)
    except HostError as exc:
        eprint(f"ERROR: {exc}")
        return 1

    requested_port = int(args.ssh_port)
    script = _remote_create_script(
        paths,
        image_url=versions["DEBIAN_CLOUD_URL"],
        image_sha512=versions["DEBIAN_CLOUD_SHA512"],
        image_version=versions["DEBIAN_CLOUD_VERSION"],
        cpus=args.cpus,
        memory_gb=args.memory_gb,
        disk_gb=args.disk_gb,
        requested_port=requested_port,
    )
    try:
        host.run_script(script, timeout=1800, stream=True)
        conn_text = host.run_capture(
            f"cat {shlex.quote(paths['connection'])}", timeout=20
        )
    except HostError as exc:
        eprint(f"ERROR: failed to start builder VM: {exc}")
        try:
            host.run_script(
                f"rm -rf {shlex.quote(paths['state_dir'])}", timeout=30, capture=True
            )
        except HostError:
            pass
        return 1
    conn = _parse_connection(conn_text)
    if "PORT" not in conn:
        eprint("ERROR: VM start did not report a port")
        return 1
    state = {
        "version": STATE_VERSION,
        "host": target,
        "guest_user": GUEST_USER,
        "guest_port": int(conn["PORT"]),
        "key_path": str(key_path),
        "workdir": GUEST_WORKDIR,
        "remote_paths": paths,
        "image": {
            "version": versions["DEBIAN_CLOUD_VERSION"],
            "url": versions["DEBIAN_CLOUD_URL"],
            "sha512": versions["DEBIAN_CLOUD_SHA512"],
        },
        "resources": {
            "cpus": args.cpus,
            "memory_gb": args.memory_gb,
            "disk_gb": args.disk_gb,
        },
        "authorized_key_fingerprints": [
            k.split()[1] if len(k.split()) > 1 else k for k in unique_keys
        ],
        "created_at": _now(),
        "ready": False,
        "last_sync": None,
        "toolchain_hash": toolchain_hash(),
    }
    save_state(state)
    print("== waiting for guest SSH")
    try:
        _wait_for_ssh(state, timeout=args.wait_timeout)
        _provision_guest(state)
    except BuilderError as exc:
        eprint(f"ERROR: {exc}")
        eprint(
            "The VM state was saved; inspect with `bin/mise run builder:ssh` and clean up "
            "with `bin/mise run builder:destroy --force`."
        )
        return 1
    state["ready"] = True
    state["ready_at"] = _now()
    trim_guest(state)
    save_state(state)

    print("\n== builder ready")
    print(f"  host target : {target}")
    print(
        f"  guest SSH   : builder@127.0.0.1:{state['guest_port']}"
        + (f" via ProxyJump {target}" if target != "local" else " (local hostfwd)")
    )
    print(f"  client key  : {key_path} (0600)")
    if target == "local":
        print(
            f"  direct SSH  : ssh -i {key_path} -p {state['guest_port']} builder@127.0.0.1"
        )
    else:
        print(
            "  direct SSH from the builder host: "
            f"ssh -i ~/.ssh/id_ed25519 -p {state['guest_port']} builder@127.0.0.1 "
            "(requires --authorize-host-keys or an extra authorized key)"
        )
    print("  shell       : bin/mise run builder:ssh")
    print("  next        : bin/mise run lint   (auto-dispatches to the builder)")
    return 0


def _host_pid_status(host: Host, paths: dict[str, str]) -> tuple[bool, str]:
    script = f"""
PIDFILE={shlex.quote(paths["pidfile"])}
if [ -f "$PIDFILE" ]; then
  pid="$(cat "$PIDFILE")"
  if kill -0 "$pid" 2>/dev/null; then echo "ALIVE $pid"; exit 0; fi
  echo "DEAD $pid"; exit 0
fi
echo "NOPID"
"""
    try:
        out = host.run_capture(script, timeout=20).strip()
    except HostError as exc:
        return False, f"host unreachable: {exc}"
    if out.startswith("ALIVE"):
        return True, f"pid {out.split()[1]}"
    if out.startswith("DEAD"):
        return False, f"pid {out.split()[1]} not running"
    return False, "no pidfile"


def status(args: argparse.Namespace) -> int:
    state = load_state()
    if not state:
        print("No builder registered on this client.")
        print(
            "Create one with: bin/mise run builder:create --host <user@kvm-host|local>"
        )
        return 1
    print("== builder state")
    print(f"  created : {state.get('created_at')}  ready: {bool(state.get('ready'))}")
    print(f"  host    : {state.get('host')}")
    print(
        f"  guest   : builder@127.0.0.1:{state.get('guest_port')} (workdir {state.get('workdir')})"
    )
    print(f"  key     : {state.get('key_path')}")
    res = state.get("resources", {})
    print(
        f"  size    : {res.get('cpus')} vCPU / {res.get('memory_gb')} GiB RAM / "
        f"{res.get('disk_gb')} GiB disk"
    )
    host = Host(state.get("host", "local"))
    paths = state["remote_paths"]
    pid_ok, pid_detail = _host_pid_status(host, paths)
    print(f"  VM pid  : {pid_detail}")
    ssh_ok = False
    if pid_ok:
        try:
            proc = subprocess.run(
                guest_ssh_argv(state, ["true"]),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
            ssh_ok = proc.returncode == 0
        except subprocess.TimeoutExpired:
            ssh_ok = False
    print(f"  guest SSH: {'reachable' if ssh_ok else 'unreachable'}")
    if ssh_ok:
        try:
            marker = guest_capture(
                state, "cat /opt/homelab/toolchain-profile 2>/dev/null || true"
            )
            toolchain_info = " ".join(marker.splitlines())
            print(f"  toolchain: {toolchain_info or 'unknown'}")
            info = durable_digest(state)
            last = state.get("last_sync") or {}
            unsynced = bool(
                int(info["files"]) > 0 and (last.get("digest") != info["digest"])
            )
            print(
                "  durable : "
                f"{info['files']} files / {int(info['bytes']) / 1048576:.1f} MiB; "
                + ("UNSYNCED changes" if unsynced else "synced")
            )
            if unsynced:
                print("            run `bin/mise run builder:sync` before destroy")
        except BuilderError as exc:
            print(f"  guest check failed: {exc}")
    if not (pid_ok and ssh_ok and state.get("ready")):
        print(
            "\nBuilder is not ready. Recover with `bin/mise run builder:ssh`, or destroy "
            "with `bin/mise run builder:destroy --force` and recreate."
        )
        return 1
    return 0


def ssh_cmd(args: argparse.Namespace) -> int:
    state = load_state()
    if not state:
        eprint("ERROR: no builder registered; run `bin/mise run builder:create` first")
        return 1
    command = args.command or []
    interactive = not command
    argv = guest_ssh_argv(
        state,
        [] if interactive else ["bash", "-lc", " ".join(command)],
        tty=interactive,
    )
    if interactive:
        print(
            f"connecting to builder (host {state.get('host')}, port {state.get('guest_port')})...",
            file=sys.stderr,
        )
        try:
            os.execvp("ssh", argv)
        except OSError as exc:
            eprint(f"ERROR: {exc}")
            return 1
    proc = subprocess.run(argv, check=False)
    return proc.returncode


def sync_cmd(args: argparse.Namespace) -> int:
    state = load_state()
    if not state:
        eprint("ERROR: no builder registered")
        return 1
    try:
        sync_durable(state, quiet=args.quiet)
    except (BuilderError, HostError) as exc:
        eprint(f"ERROR: {exc}")
        return 1
    return 0


def destroy(args: argparse.Namespace) -> int:
    state = load_state()
    if not state:
        print("No builder registered on this client.")
        return 0
    host = Host(state.get("host", "local"))
    paths = state["remote_paths"]
    reachable = True
    digest: dict[str, object] | None = None
    try:
        host.run_capture(
            f"test -d {shlex.quote(paths['state_dir'])} && echo exists || echo missing",
            timeout=15,
        )
        try:
            digest = durable_digest(state)
        except BuilderError:
            digest = None
    except HostError as exc:
        reachable = False
        eprint(f"WARN: builder host unreachable: {exc}")
    if reachable and digest is not None and int(digest["files"]) > 0:
        last = state.get("last_sync") or {}
        if last.get("digest") != digest["digest"] and not args.force:
            print(
                f"REFUSING to destroy: builder has unsynced durable state "
                f"({digest['files']} files, {int(digest['bytes']) / 1048576:.1f} MiB under out/ and keys/)."
            )
            print(
                "Run `bin/mise run builder:sync` first, or re-run destroy with `--force` to discard it."
            )
            return 1
        if last.get("digest") != digest["digest"] and args.force:
            print(
                f"WARN: --force: discarding {digest['files']} unsynced durable files "
                f"({int(digest['bytes']) / 1048576:.1f} MiB)"
            )
    if not reachable and not args.force:
        print(
            "REFUSING to destroy: builder host is unreachable, so durable state cannot be "
            "checked or cleaned. Reconnect and retry, or use `--force` to forget the client "
            "state (the remote VM disk will remain)."
        )
        return 1
    if reachable:
        script = f"""
STATE_DIR={shlex.quote(paths["state_dir"])}
PIDFILE={shlex.quote(paths["pidfile"])}
if [ -f "$PIDFILE" ]; then
  pid="$(cat "$PIDFILE")"
  if kill -0 "$pid" 2>/dev/null; then
    echo "== stopping VM pid $pid"
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    if kill -0 "$pid" 2>/dev/null; then kill -9 "$pid" 2>/dev/null || true; sleep 1; fi
  fi
fi
rm -rf "$STATE_DIR"
echo "== removed $STATE_DIR"
"""
        try:
            host.run_script(script, timeout=60, stream=True)
        except HostError as exc:
            eprint(f"ERROR: failed to destroy remote builder state: {exc}")
            if not args.force:
                return 1
            eprint("WARN: removing local state anyway due to --force")
    else:
        print("WARN: forgetting local builder state only; remote VM disk may remain")
    clear_local_state()
    print(
        "Builder destroyed (local key + connection state removed; cloud image cache kept on host)."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(
        prog="builder",
        description="Manage the ephemeral Debian 13 builder VM",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_create = sub.add_parser(
        "create", help="preflight, boot and provision a builder VM"
    )
    p_create.add_argument(
        "--host",
        default=None,
        help="local or SSH destination (default: $HOMELAB_BUILDER_HOST or local)",
    )
    p_create.add_argument("--cpus", type=int, default=DEFAULT_CPUS)
    p_create.add_argument("--memory-gb", type=int, default=DEFAULT_MEMORY_GB)
    p_create.add_argument("--disk-gb", type=int, default=DEFAULT_DISK_GB)
    p_create.add_argument(
        "--ssh-port", type=int, default=0, help="host loopback hostfwd port (0 = auto)"
    )
    p_create.add_argument("--wait-timeout", type=float, default=300)
    p_create.add_argument(
        "--authorize-key", action="append", default=[], help="extra SSH public key file"
    )
    p_create.add_argument(
        "--authorize-pubkey",
        action="append",
        default=[],
        help="extra SSH public key string",
    )
    p_create.add_argument(
        "--authorize-host-keys",
        action="store_true",
        help="also authorize the host user's default public keys",
    )
    p_create.set_defaults(func=create)

    p_status = sub.add_parser("status", help="show builder state and reachability")
    p_status.set_defaults(func=status)

    p_ssh = sub.add_parser(
        "ssh", help="open an interactive shell or run a command in the builder"
    )
    p_ssh.add_argument("command", nargs=argparse.REMAINDER)
    p_ssh.set_defaults(func=ssh_cmd)

    p_sync = sub.add_parser(
        "sync", help="pull durable outputs (out/, keys/) back to the client"
    )
    p_sync.add_argument("--quiet", action="store_true")
    p_sync.set_defaults(func=sync_cmd)

    p_destroy = sub.add_parser(
        "destroy", help="stop and remove the builder (refuses unsynced state)"
    )
    p_destroy.add_argument(
        "--force",
        action="store_true",
        help="discard unsynced durable state / ignore unreachable host",
    )
    p_destroy.set_defaults(func=destroy)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        eprint("interrupted")
        return 130
    except (BuilderError, HostError) as exc:
        eprint(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
