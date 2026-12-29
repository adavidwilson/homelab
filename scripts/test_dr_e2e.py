#!/usr/bin/env python3
"""Offline QEMU disaster-recovery acceptance harness.

Phase 1 (`--prepare-fixture`, needs network once on the builder): run
`scripts/test_bootstrap_e2e.py` against a test image with a synthetic
`lab.test` site environment and behave-like test Wi-Fi seed, then keep the
installed disk, OVMF vars, TPM state and seed as a fixture.

Phase 2 (default, no Internet path in either VM): boot the fixture as the
source appliance, configure SFTP primary + mirror targets through the operator
CLI, run a full backup, rotate the offsite copy to a local repo, disable the
primary repository, boot a fresh test image and restore the full system from
the offsite copy. Both QEMU user networks use `restrict=on`; only the Incus API
hostfwd and an explicit guestfwd proxy to a loopback SFTP endpoint are allowed.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import inject_seed
import test_bootstrap_e2e as TB
import test_e2e as TE

OVMF_VARS = Path(TE.OVMF_VARS)
OVERALL_DEFAULT = 14400


class HarnessError(RuntimeError):
    pass


def log(msg):
    print(
        f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {msg}",
        flush=True,
    )


def run_cmd(cmd, *, timeout=600, check=True, env=None, input_text=None, cwd=None):
    try:
        p = subprocess.run(
            [str(c) for c in cmd],
            check=False,
            capture_output=True,
            text=True,
            input=input_text,
            timeout=timeout,
            env=env,
            cwd=str(cwd) if cwd else None,
        )
    except subprocess.TimeoutExpired as exc:
        raise HarnessError(
            f"command timed out after {timeout}s: {' '.join(map(str, cmd))}"
        ) from exc
    if check and p.returncode != 0:
        raise HarnessError(
            f"command failed ({p.returncode}): {' '.join(map(str, cmd))}\n"
            f"{(p.stderr or '')[-2000:]}\n{(p.stdout or '')[-1000:]}"
        )
    return p


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def last_json(text):
    decoder = json.JSONDecoder()
    index = text.rfind("\n{")
    if index == -1:
        index = text.find("{")
    if index == -1:
        raise HarnessError(f"no JSON object in command output: {text[-1000:]}")
    try:
        obj, _ = decoder.raw_decode(
            text[index + 1 :] if text[index] == "\n" else text[index:]
        )
        return obj
    except json.JSONDecodeError as exc:
        raise HarnessError(f"invalid JSON in command output: {text[-1000:]}") from exc


def make_test_site_env(path: Path, full: bool) -> Path:
    base = (ROOT / "site.env.example").read_text()
    overrides = {
        "SITE_HOSTNAME": "atlas",
        "SITE_TIMEZONE": "America/New_York",
        "LAB_DOMAIN": "lab.test",
        "UPDATE_SERVER_URL": "http://10.10.0.3:8080/os",
        "UPDATE_CHANNEL": "custom",
        "CADDY_ACME_MODE": "internal",
        "CADDY_ACME_EMAIL": "admin@lab.test",
        "ENABLE_HERMES": "true" if full else "false",
    }
    lines = []
    seen = set()
    for line in base.splitlines():
        if "=" in line and not line.startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in overrides:
                lines.append(f"{key}={overrides[key]}")
                seen.add(key)
                continue
        lines.append(line)
    for key, value in overrides.items():
        if key not in seen:
            lines.append(f"{key}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    return path


def prepare_fixture(args) -> int:
    fixture_dir = (
        Path(args.fixture_dir)
        if args.fixture_dir
        else ROOT / "out/test-e2e" / f"dr-fixture-{'full' if args.full else 'core'}"
    ).resolve()
    fixture_dir.mkdir(parents=True, exist_ok=True)
    meta_file = fixture_dir / "fixture.json"
    if meta_file.is_file() and not args.force:
        raise HarnessError(
            f"fixture already exists at {fixture_dir}; pass --force to rebuild"
        )
    if meta_file.is_file() and args.force:
        shutil.rmtree(fixture_dir)
        fixture_dir.mkdir(parents=True, exist_ok=True)
    image = Path(args.image).resolve()
    if not image.is_file():
        raise HarnessError(f"test image not found: {image}")
    site_env = make_test_site_env(fixture_dir / "test-site.env", args.full)
    bootstrap_dir = fixture_dir / "bootstrap"
    if bootstrap_dir.exists() and args.force:
        shutil.rmtree(bootstrap_dir)
    bootstrap_dir.mkdir(parents=True, exist_ok=True)
    log(f"preparing {'full' if args.full else 'core'} DR fixture at {fixture_dir}")
    cmd = [
        sys.executable,
        str(ROOT / "scripts/test_bootstrap_e2e.py"),
        "--image",
        str(image),
        "--workdir",
        str(bootstrap_dir),
        "--site-env",
        str(site_env),
        "--skip-update-mirror-checks",
        "--timeout",
        str(args.fixture_timeout or (14400 if args.full else 7200)),
    ]
    if args.full:
        cmd.append("--full")
    if args.mem:
        cmd += ["--mem", args.mem]
    if args.smp:
        cmd += ["--smp", args.smp]
    if args.target_size:
        cmd += ["--target-size", args.target_size]
    log_path = fixture_dir / "prepare.log"
    with open(log_path, "w") as logf:
        proc = subprocess.run(
            cmd,
            cwd=str(ROOT),
            stdout=logf,
            stderr=subprocess.STDOUT,
            timeout=args.fixture_timeout or (14400 if args.full else 7200),
            check=False,
        )
    if proc.returncode != 0:
        raise HarnessError(
            f"fixture bootstrap failed rc={proc.returncode}; see {log_path}"
        )
    summary_file = bootstrap_dir / "summary.json"
    summary = json.loads(summary_file.read_text()) if summary_file.is_file() else {}
    if summary.get("error"):
        raise HarnessError(f"fixture bootstrap recorded an error: {summary['error']}")
    target_img = bootstrap_dir / "target.img"
    vars_file = bootstrap_dir / "ovmf_vars.fd"
    tpm_state = bootstrap_dir / "tpm-state"
    seed = bootstrap_dir / "bootstrap-test-seed.tar"
    for path, label in (
        (target_img, "installed target disk"),
        (vars_file, "OVMF vars"),
        (tpm_state, "TPM state directory"),
        (seed, "bootstrap test seed"),
    ):
        if not path.exists():
            raise HarnessError(f"fixture missing {label}: {path}")
    meta = {
        "format": "atlas-dr-fixture/1",
        "full": bool(args.full),
        "image": str(image),
        "bootstrap_workdir": str(bootstrap_dir),
        "target_img": str(target_img),
        "vars_file": str(vars_file),
        "tpm_state": str(tpm_state),
        "seed": str(seed),
        "site_env": str(site_env),
        "target_size": args.target_size or ("110G" if args.full else "70G"),
        "prepared_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "bootstrap_summary": str(summary_file),
    }
    meta_file.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
    log(f"fixture ready: {meta_file}")
    return 0


def load_fixture(path: Path, full: bool):
    meta_file = path / "fixture.json"
    if not meta_file.is_file():
        raise HarnessError(
            f"no DR fixture at {path}; run test:e2e:dr -- --prepare-fixture"
        )
    meta = json.loads(meta_file.read_text())
    if bool(meta.get("full")) != bool(full):
        raise HarnessError(
            f"fixture at {path} is full={meta.get('full')}, "
            f"but this run has full={bool(full)}; rebuild or change --full"
        )
    for key in ("target_img", "vars_file", "tpm_state", "seed", "image"):
        if not Path(meta[key]).exists():
            raise HarnessError(f"fixture path missing: {meta[key]}")
    return meta


def write_proxy(path: Path):
    path.write_text(
        "#!/bin/sh\nexec socat - TCP:127.0.0.1:22\n",
    )
    os.chmod(path, 0o755)


def setup_sftp_double(workdir: Path):
    """Use the builder's existing loopback sshd as a disposable SFTP target.

    The harness appends one ephemeral public key to the builder user's
    authorized_keys and removes it (restoring the exact original file) in
    cleanup. QEMU guestfwd bridges the guest-visible 10.0.2.100:2222 endpoint
    to this loopback sshd, so no host bridge or root access is needed.
    """
    user = getpass.getuser()
    home = Path.home()
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    auth_keys = ssh_dir / "authorized_keys"
    original = auth_keys.read_bytes() if auth_keys.is_file() else None
    original_mode = auth_keys.stat().st_mode & 0o777 if auth_keys.is_file() else None
    key = workdir / "sftp-test-key"
    run_cmd(
        [
            "ssh-keygen",
            "-q",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            "atlas-dr-e2e",
            "-f",
            str(key),
        ],
        timeout=60,
    )
    pub = Path(str(key) + ".pub").read_text().strip()
    existing = (original or b"").decode(errors="replace")
    if existing and not existing.endswith("\n"):
        existing += "\n"
    auth_keys.write_text(existing + pub + "\n")
    os.chmod(auth_keys, 0o600)
    scanned = run_cmd(["ssh-keyscan", "-T", "5", "127.0.0.1"], timeout=30)
    host_keys = []
    for line in scanned.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and not line.startswith("#"):
            host_keys.append((parts[1], parts[2]))
    if not host_keys:
        raise HarnessError("could not read builder sshd host keys")
    known_hosts = workdir / "sftp-known-hosts"
    lines = []
    for key_type, key_b64 in host_keys:
        lines.append(f"127.0.0.1 {key_type} {key_b64}")
        lines.append(f"[10.0.2.100]:2222 {key_type} {key_b64}")
    known_hosts.write_text("\n".join(lines) + "\n")
    os.chmod(known_hosts, 0o600)
    try:
        p = run_cmd(
            [
                "sftp",
                "-b",
                "-",
                "-i",
                str(key),
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "BatchMode=yes",
                "-o",
                f"UserKnownHostsFile={known_hosts}",
                "-o",
                "StrictHostKeyChecking=yes",
                "-P",
                "22",
                f"{user}@127.0.0.1",
            ],
            timeout=30,
            check=False,
            input_text="pwd\n",
        )
    except Exception:
        restore_authorized_keys(auth_keys, original, original_mode)
        raise
    if p.returncode != 0:
        restore_authorized_keys(auth_keys, original, original_mode)
        raise HarnessError(
            "builder sshd does not accept the temporary SFTP test key: "
            f"{(p.stderr or '')[-500:]}"
        )
    primary_repo = workdir / "primary-repo"
    mirror_repo = workdir / "mirror-repo"
    primary_repo.mkdir(parents=True, exist_ok=True)
    mirror_repo.mkdir(parents=True, exist_ok=True)
    return {
        "user": user,
        "key": key,
        "known_hosts": known_hosts,
        "primary_repo": primary_repo,
        "mirror_repo": mirror_repo,
        "auth_keys": auth_keys,
        "original": original,
        "original_mode": original_mode,
    }


def restore_authorized_keys(auth_keys: Path, original, original_mode):
    try:
        if original is None:
            auth_keys.unlink(missing_ok=True)
        else:
            auth_keys.write_bytes(original)
            if original_mode is not None:
                os.chmod(auth_keys, original_mode)
    except OSError as exc:
        log(f"WARNING: could not restore {auth_keys}: {exc}")


class VM:
    def __init__(self, *, proc, qmp, swtpm_pid, qemu_out, run_dir, vars_file):
        self.proc = proc
        self.qmp = qmp
        self.swtpm_pid = swtpm_pid
        self.qemu_out = qemu_out
        self.run_dir = run_dir
        self.vars_file = vars_file


def launch_vm(
    run_dir: Path,
    target_disk: Path,
    target_format: str,
    *,
    vars_src: Path,
    tpm_src: Path | None,
    seed_tar: Path,
    image: Path,
    install_boot: bool,
    api_port: int,
    proxy: Path,
    mem: str,
    smp: str,
    boot_timeout: int,
):
    run_dir.mkdir(parents=True, exist_ok=True)
    vars_file = run_dir / "ovmf_vars.fd"
    shutil.copy2(vars_src, vars_file)
    tpm_state = run_dir / "tpm-state"
    if tpm_state.exists():
        shutil.rmtree(tpm_state)
    if tpm_src is not None:
        shutil.copytree(tpm_src, tpm_state)
    else:
        tpm_state.mkdir(parents=True)
    swtpm_sock, swtpm_pid = TE.start_swtpm(run_dir)
    install_media = None
    if install_boot:
        install_media = run_dir / "install-media.img"
        shutil.copy2(image, install_media)
        inject_seed.inject(install_media, seed_tar, 512)
    qmp_sock = run_dir / "qmp.sock"
    serial_log = run_dir / "serial.log"
    qemu_log = run_dir / "qemu.log"
    if target_format == "raw":
        drive_opts = (
            f"if=none,id=targetdrv,format=raw,file={target_disk},"
            "cache=none,aio=io_uring,discard=unmap"
        )
    else:
        drive_opts = (
            f"if=none,id=targetdrv,format=qcow2,file={target_disk},cache=writeback"
        )
    netdev = (
        "user,id=net0,restrict=on,"
        f"hostfwd=tcp:127.0.0.1:{api_port}-10.0.2.15:8443,"
        f"guestfwd=tcp:10.0.2.100:2222-cmd:{proxy}"
    )
    cmd = [
        "qemu-system-x86_64",
        "-machine",
        "q35,smm=on",
        "-global",
        "driver=cfi.pflash01,property=secure,value=on",
        "-accel",
        "kvm",
        "-cpu",
        "host",
        "-smp",
        smp,
        "-m",
        mem,
        "-display",
        "none",
        "-serial",
        f"file:{serial_log}",
        "-qmp",
        f"unix:{qmp_sock},server=on,wait=off",
        "-drive",
        f"if=pflash,format=raw,readonly=on,file={TE.OVMF_CODE_SECBOOT}",
        "-drive",
        f"if=pflash,format=raw,file={vars_file}",
        "-chardev",
        f"socket,id=chrtpm,path={swtpm_sock}",
        "-tpmdev",
        "emulator,id=tpm0,chardev=chrtpm",
        "-device",
        "tpm-crb,tpmdev=tpm0",
        "-drive",
        drive_opts,
        "-device",
        "nvme,drive=targetdrv,serial=ATLAS-NVME-1,id=nvme0,bootindex=2",
        "-netdev",
        netdev,
        "-device",
        "virtio-net-pci,netdev=net0,mac=52:54:00:aa:bb:cc",
    ]
    if install_media is not None:
        cmd += [
            "-drive",
            f"if=none,id=usbdrv,format=raw,file={install_media},cache=none",
            "-device",
            "qemu-xhci,id=xhci",
            "-device",
            "usb-storage,bus=xhci.0,drive=usbdrv,id=usbstick,bootindex=1",
        ]
    qemu_out = open(qemu_log, "wb")  # noqa: SIM115 - kept open for QEMU lifetime
    proc = subprocess.Popen(cmd, stdout=qemu_out, stderr=subprocess.STDOUT)
    qmp = None
    deadline = time.time() + boot_timeout
    try:
        if install_boot:
            detached = False
            while time.time() < deadline and proc.poll() is None:
                if qmp is None and qmp_sock.exists():
                    try:
                        _, qmp = TE.find_qmp(qmp_sock)
                    except OSError:
                        qmp = None
                if TE.has_install_complete_var(vars_file):
                    if qmp is not None:
                        TE.qmp_cmd(qmp, "device_del", {"id": "usbstick"})
                    detached = True
                    break
                time.sleep(0.5)
            if not detached:
                raise HarnessError("QEMU exited before install completed")
        log(f"waiting for host Incus API on 127.0.0.1:{api_port} ({run_dir.name})")
        api_start = time.time()
        while time.time() < deadline:
            if proc.poll() is not None:
                raise HarnessError("QEMU exited while waiting for the host Incus API")
            if TB.api_ready("127.0.0.1", api_port):
                break
            time.sleep(5)
        else:
            raise HarnessError("host Incus API did not become reachable")
        log(f"host API ready after {time.time() - api_start:.1f}s")
        time.sleep(10)
    except Exception:
        with contextlib.suppress(OSError, ValueError):
            if qmp is not None:
                TE.qmp_cmd(qmp, "quit")
        if proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=15)
            if proc.poll() is None:
                proc.kill()
        qemu_out.close()
        with contextlib.suppress(OSError, ValueError):
            os.kill(int(swtpm_pid.read_text().strip()), 15)
        raise
    return VM(
        proc=proc,
        qmp=qmp,
        swtpm_pid=swtpm_pid,
        qemu_out=qemu_out,
        run_dir=run_dir,
        vars_file=vars_file,
    )


def stop_vm(vm: VM):
    if vm is None:
        return
    with contextlib.suppress(OSError, ValueError):
        if vm.qmp is not None:
            TE.qmp_cmd(vm.qmp, "quit")
    if vm.proc.poll() is None:
        vm.proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            vm.proc.wait(timeout=15)
        if vm.proc.poll() is None:
            vm.proc.kill()
    with contextlib.suppress(OSError):
        vm.qemu_out.close()
    with contextlib.suppress(OSError, ValueError, ProcessLookupError):
        os.kill(int(vm.swtpm_pid.read_text().strip()), 15)


def incus_env(workdir: Path, api_port: int):
    conf = workdir / "incus-conf"
    TB.write_operator_incus_conf(conf, "127.0.0.1", api_port)
    env = os.environ.copy()
    env["INCUS_CONF"] = str(conf)
    env["PATH"] = f"{ROOT / 'scripts'}:{TB.operator_path()}"
    return env


def incus_run(env, args, *, timeout=120, check=True):
    p = subprocess.run(
        ["incus"] + [str(a) for a in args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and p.returncode != 0:
        raise HarnessError(
            f"incus command failed ({p.returncode}): {' '.join(map(str, args))}\n"
            f"{(p.stderr or '')[-2000:]}\n{(p.stdout or '')[-1000:]}"
        )
    return p


def incus_exec(env, guest, cmd, *, timeout=180, check=True):
    return incus_run(
        env,
        ["exec", "-T", guest, "--"] + [str(c) for c in cmd],
        timeout=timeout,
        check=check,
    )


def wait_guest_exec(env, guest, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = incus_exec(env, guest, ["true"], timeout=30, check=False)
        if p.returncode == 0:
            return
        time.sleep(3)
    raise HarnessError(f"guest {guest} did not become exec-ready")


def dr_run(env, args, *, timeout=600, check=True):
    cmd = [sys.executable, str(ROOT / "scripts/dr.py")] + [str(a) for a in args]
    log(f"dr.py {' '.join(map(str, args))}")
    p = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and p.returncode != 0:
        raise HarnessError(
            f"dr.py failed ({p.returncode}): {' '.join(map(str, args))}\n"
            f"{(p.stderr or '')[-3000:]}\n{(p.stdout or '')[-2000:]}"
        )
    return p


def expected_guests(full: bool):
    guests = {"mgmt", "update-server", "caddy", "dns", "monitoring", "test-app"}
    if full:
        guests.add("hermes")
    return guests


def guest_states(env):
    p = incus_run(env, ["list", "--format", "json"], timeout=60)
    instances = json.loads(p.stdout)
    return {i.get("name"): (i.get("status") or "").upper() for i in instances}


def check_running(env, full: bool):
    states = guest_states(env)
    expected = expected_guests(full)
    missing = sorted(expected - set(states))
    if missing:
        raise HarnessError(f"missing guests: {missing} (have {sorted(states)})")
    down = {
        name: states[name] for name in sorted(expected) if states[name] != "RUNNING"
    }
    if down:
        raise HarnessError(f"guests not running: {down}")
    return states


def verify_offline(env):
    p = incus_exec(
        env,
        "mgmt",
        [
            "python3",
            "-c",
            "import socket; socket.create_connection(('1.1.1.1', 443), 3)",
        ],
        timeout=20,
        check=False,
    )
    if p.returncode == 0:
        raise HarnessError(
            "test VM has an Internet path; expected offline QEMU network"
        )
    site = incus_exec(env, "mgmt", ["cat", "/srv/homelab/site.env"], timeout=30)
    if "CADDY_ACME_MODE=internal" not in site.stdout:
        raise HarnessError("test site environment is not using internal test TLS")
    if "LAB_DOMAIN=lab.test" not in site.stdout:
        raise HarnessError("test site environment is not using lab.test")


def set_marker(env, guest, token):
    wait_guest_exec(env, guest)
    incus_exec(
        env,
        guest,
        ["sh", "-c", f"mkdir -p /root && printf '%s\\n' {token} > /root/dr-marker"],
        timeout=60,
    )


def get_marker(env, guest):
    return incus_exec(env, guest, ["cat", "/root/dr-marker"], timeout=60).stdout.strip()


def add_sftp_target(
    env,
    api_port: int,
    *,
    name: str,
    role: str,
    path: Path,
    sftp,
    ssh_secret_name: str | None = None,
):
    extra = ["--ssh-secret-name", ssh_secret_name] if ssh_secret_name else []
    result = dr_run(
        env,
        [
            "target",
            "add",
            "--name",
            name,
            "--kind",
            "sftp",
            "--role",
            role,
            "--host",
            "127.0.0.1",
            "--port",
            api_port,
            "--target-host",
            "127.0.0.1",
            "--target-user",
            sftp["user"],
            "--target-port",
            "22",
            "--mgmt-target-host",
            "10.0.2.100",
            "--mgmt-target-port",
            "2222",
            "--path",
            str(path),
            "--ssh-key-file",
            str(sftp["key"]),
            "--known-hosts-file",
            str(sftp["known_hosts"]),
        ]
        + extra,
        timeout=900,
    )
    payload = last_json(result.stdout)
    if payload.get("status") != "ready":
        raise HarnessError(f"target {name} did not initialize: {payload}")
    log(f"target {name} ready ({role})")


def test_targets(env):
    for name in ("primary", "offsite"):
        p = incus_exec(
            env,
            "mgmt",
            ["/usr/local/sbin/homelab-backup", "target-test", name],
            timeout=300,
            check=False,
        )
        if p.returncode != 0:
            raise HarnessError(
                f"target-test {name} failed: {(p.stderr or p.stdout)[-1000:]}"
            )


def run_backup(env, full: bool, timeout: int):
    started = time.time()
    p = incus_exec(
        env,
        "mgmt",
        ["/usr/local/sbin/homelab-backup", "create"],
        timeout=timeout,
        check=False,
    )
    if p.returncode != 0:
        raise HarnessError(
            f"backup create failed rc={p.returncode}: {(p.stderr or p.stdout)[-3000:]}"
        )
    status = json.loads(
        incus_exec(env, "mgmt", ["cat", "/var/lib/homelab/backup-status.json"]).stdout
    )
    if status.get("state") != "success":
        raise HarnessError(f"backup status is not success: {status}")
    expected = expected_guests(full)
    if not expected.issubset(set(status.get("guests") or [])):
        raise HarnessError(f"backup missing guests: {status.get('guests')}")
    if "offsite" not in (status.get("mirrors") or {}):
        raise HarnessError(f"backup did not report offsite mirror copy: {status}")
    if (status.get("mirrors") or {}).get("offsite", {}).get("state") != "copied":
        raise HarnessError(f"offsite mirror copy failed: {status.get('mirrors')}")
    log(f"backup completed in {time.time() - started:.1f}s: {status.get('run_id')}")
    primary = json.loads(
        incus_exec(
            env,
            "mgmt",
            ["/usr/local/sbin/homelab-backup", "list", "--target", "primary"],
        ).stdout
    )
    if not primary.get("runs"):
        raise HarnessError("primary repository has no backup runs")
    offsite = json.loads(
        incus_exec(
            env,
            "mgmt",
            ["/usr/local/sbin/homelab-backup", "list", "--target", "offsite"],
        ).stdout
    )
    if not offsite.get("runs"):
        raise HarnessError("offsite repository has no backup runs")
    verify = json.loads(
        incus_exec(
            env,
            "mgmt",
            ["/usr/local/sbin/homelab-backup", "verify", "--target", "offsite"],
            timeout=1800,
        ).stdout
    )
    if not verify.get("ok"):
        raise HarnessError(f"offsite restic check failed: {verify}")
    return status


def test_rotate_flow(env, workdir: Path):
    """Exercise target-add + rotated-drive copy on a tiny restic repo."""
    restic = shutil.which("restic")
    if not restic:
        raise HarnessError("restic is missing from the operator PATH")
    name = f"e2e-rotate-{os.getpid()}"
    src = workdir / "rotate-src"
    dst = workdir / "rotate-dst"
    src.mkdir(parents=True, exist_ok=True)
    dst.mkdir(parents=True, exist_ok=True)
    payload = workdir / "rotate-payload.txt"
    payload.write_text("atlas-dr rotate test\n")
    target_add = dr_run(
        env,
        [
            "target",
            "add",
            "--name",
            name,
            "--kind",
            "local",
            "--role",
            "rotated",
            "--path",
            str(src),
        ],
        timeout=120,
    )
    last_json(target_add.stdout)
    cfg_dir = ROOT / "secrets" / "backup"
    pass_file = cfg_dir / f"{name}.pass"
    try:
        if not pass_file.is_file():
            raise HarnessError(f"rotate test target password missing: {pass_file}")
        run_cmd(
            [restic, "-r", str(src), "--password-file", str(pass_file), "init"],
            timeout=120,
        )
        run_cmd(
            [
                restic,
                "-r",
                str(src),
                "--password-file",
                str(pass_file),
                "backup",
                "--tag",
                "atlas-dr",
                "--host",
                "rotate-test",
                str(payload),
            ],
            timeout=120,
        )
        p = dr_run(
            env,
            ["rotate", "--from", name, "--path", str(dst)],
            timeout=600,
        )
        out = last_json(p.stdout)
        if out.get("snapshots", 0) < 1:
            raise HarnessError(f"rotate did not copy snapshots: {out}")
    finally:
        for path in (
            cfg_dir / f"{name}.json",
            pass_file,
            cfg_dir / f"{name}.key",
            cfg_dir / f"{name}.key.pub",
            cfg_dir / f"{name}.known_hosts",
        ):
            path.unlink(missing_ok=True)
    log("rotated-drive copy flow PASSED")


def verify_restored(env, full: bool, token: str):
    states = check_running(env, full)
    markers = {}
    for guest in ("test-app", "caddy") + (("hermes",) if full else ()):
        path = "/var/lib/caddy/dr-marker" if guest == "caddy" else "/root/dr-marker"
        value = incus_exec(env, guest, ["cat", path], timeout=60).stdout.strip()
        if value != token:
            raise HarnessError(f"marker mismatch on {guest}: {value!r} != {token!r}")
        markers[guest] = value
    health = incus_exec(
        env,
        "mgmt",
        ["python3", "/srv/homelab/scripts/health_checks.py"],
        timeout=300,
        check=False,
    )
    try:
        checks = json.loads(health.stdout)
    except json.JSONDecodeError as exc:
        raise HarnessError(
            f"health_checks.py did not return JSON: {health.stdout[-1000:]}"
        ) from exc
    failed = {k: v for k, v in checks.items() if v != "pass"}
    if health.returncode != 0 or failed:
        raise HarnessError(f"health checks failed: {failed}")
    status = json.loads(
        incus_exec(
            env, "mgmt", ["cat", "/var/lib/homelab/reconcile-status.json"], timeout=60
        ).stdout
    )
    if status.get("state") != "healthy":
        raise HarnessError(f"reconcile status after restore is not healthy: {status}")
    domain = "lab.test"
    caddy = incus_exec(
        env,
        "caddy",
        [
            "curl",
            "-k",
            "-fsS",
            "--max-time",
            "15",
            "--resolve",
            f"caddy.{domain}:443:127.0.0.1",
            f"https://caddy.{domain}/",
        ],
        timeout=60,
    )
    if "Homelab Caddy HTTPS ingress: OK" not in caddy.stdout:
        raise HarnessError(f"Caddy HTTPS ingress check failed: {caddy.stdout!r}")
    verify_offline(env)
    result = {"states": states, "markers": markers, "health_checks": len(checks)}
    if full:
        ssh_check = incus_exec(
            env,
            "mgmt",
            [
                "ssh",
                "-i",
                "/root/.ssh/homelab_hermes_ed25519",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "ConnectTimeout=5",
                "root@10.10.0.40",
                "hostname",
            ],
            timeout=60,
        )
        if ssh_check.stdout.strip() != "hermes":
            raise HarnessError(f"Hermes SSH check failed: {ssh_check.stdout!r}")
        webapp = json.loads(
            incus_exec(
                env,
                "caddy",
                [
                    "curl",
                    "-fsS",
                    "--max-time",
                    "10",
                    "http://10.10.0.40:9120/api/status",
                ],
                timeout=30,
            ).stdout
        )
        if not webapp.get("gateway_running") or not webapp.get("auth_required"):
            raise HarnessError(f"Hermes webapp status check failed: {webapp}")
        result["hermes_ssh"] = "ok"
        result["hermes_webapp"] = "ok"
    return result


def test_file_restore(env, workdir: Path, token: str):
    out = workdir / "file-restore"
    if out.exists():
        shutil.rmtree(out)
    dr_run(
        env,
        [
            "restore",
            "--from",
            "offsite",
            "--guest",
            "test-app",
            "--file",
            "/root/dr-marker",
            "--out",
            str(out),
        ],
        timeout=1800,
    )
    restored = out / "root" / "dr-marker"
    if not restored.is_file() or restored.read_text().strip() != token:
        raise HarnessError("file restore did not reproduce the guest marker")
    log("per-file restore PASSED")


def test_guest_restore(env, api_port: int, token: str, timeout: int):
    dr_run(
        env,
        [
            "restore",
            "--from",
            "offsite",
            "--host",
            "127.0.0.1",
            "--port",
            api_port,
            "--guest",
            "test-app",
            "--replace",
        ],
        timeout=timeout,
    )
    wait_guest_exec(env, "test-app", timeout=180)
    value = get_marker(env, "test-app")
    if value != token:
        raise HarnessError(f"per-guest restore marker mismatch: {value!r}")
    states = guest_states(env)
    if states.get("test-app") != "RUNNING":
        raise HarnessError(f"restored guest is not running: {states.get('test-app')}")
    log("per-guest restore PASSED")


def cleanup_evidence(workdir: Path, summary: dict):
    (workdir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n"
    )
    outdir = ROOT / "out/evidence"
    outdir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(workdir / "summary.json", outdir / "dr-e2e-summary.json")


def run_acceptance(args) -> int:
    fixture_dir = (
        Path(args.fixture_dir)
        if args.fixture_dir
        else ROOT / "out/test-e2e" / f"dr-fixture-{'full' if args.full else 'core'}"
    ).resolve()
    fixture = load_fixture(fixture_dir, args.full)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    workdir = (
        Path(args.workdir) if args.workdir else ROOT / "out/test-e2e" / f"dr-{stamp}"
    ).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    log(f"workdir: {workdir}")
    started = time.time()
    mem = args.mem or ("12288" if args.full else "8192")
    smp = args.smp or ("6" if args.full else "4")
    timeout = args.timeout or OVERALL_DEFAULT
    token = f"atlas-dr-e2e-{stamp}"
    summary = {
        "workdir": str(workdir),
        "fixture": str(fixture_dir),
        "full": bool(args.full),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "marker": token,
    }
    source_vm = None
    target_vm = None
    sftp = None
    api_port = free_port()
    proxy = workdir / "sftp-proxy.sh"
    rc = 1
    try:
        proxy.parent.mkdir(parents=True, exist_ok=True)
        write_proxy(proxy)
        sftp = setup_sftp_double(workdir)
        summary["sftp_repo"] = str(sftp["mirror_repo"])

        # --- source appliance from fixture -----------------------------------
        source_dir = workdir / "source"
        source_dir.mkdir(parents=True, exist_ok=True)
        overlay = source_dir / "target.qcow2"
        run_cmd(
            [
                "qemu-img",
                "create",
                "-f",
                "qcow2",
                "-b",
                fixture["target_img"],
                "-F",
                "raw",
                str(overlay),
            ],
            timeout=120,
        )
        source_vm = launch_vm(
            source_dir,
            overlay,
            "qcow2",
            vars_src=Path(fixture["vars_file"]),
            tpm_src=Path(fixture["tpm_state"]),
            seed_tar=Path(fixture["seed"]),
            image=Path(fixture["image"]),
            install_boot=False,
            api_port=api_port,
            proxy=proxy,
            mem=mem,
            smp=smp,
            boot_timeout=min(timeout, 1800),
        )
        source_env = incus_env(source_dir, api_port)
        check_running(source_env, args.full)
        verify_offline(source_env)
        for guest in ("test-app", "caddy") + (("hermes",) if args.full else ()):
            if guest == "caddy":
                wait_guest_exec(source_env, guest)
                incus_exec(
                    source_env,
                    guest,
                    [
                        "sh",
                        "-c",
                        f"mkdir -p /var/lib/caddy && printf '%s\\n' {token} > /var/lib/caddy/dr-marker",
                    ],
                )
            else:
                set_marker(source_env, guest, token)
        log("source markers written")

        add_sftp_target(
            source_env,
            api_port,
            name="primary",
            role="primary",
            path=sftp["primary_repo"],
            sftp=sftp,
        )
        add_sftp_target(
            source_env,
            api_port,
            name="offsite",
            role="mirror",
            path=sftp["mirror_repo"],
            sftp=sftp,
            ssh_secret_name="primary",
        )
        test_targets(source_env)
        test_rotate_flow(source_env, workdir)
        backup_status = run_backup(
            source_env, args.full, args.backup_timeout or timeout
        )
        summary["backup"] = {
            "run_id": backup_status.get("run_id"),
            "duration_s": backup_status.get("duration_s"),
            "guests": backup_status.get("guests"),
            "mirrors": backup_status.get("mirrors"),
        }

        # Flush guests, stop source, and simulate loss of the primary repo.
        for guest in sorted(expected_guests(args.full)):
            incus_exec(source_env, guest, ["sync"], timeout=60, check=False)
        stop_vm(source_vm)
        source_vm = None
        overlay.unlink(missing_ok=True)
        lost = sftp["primary_repo"].with_name(sftp["primary_repo"].name + ".lost")
        if lost.exists():
            shutil.rmtree(lost)
        sftp["primary_repo"].rename(lost)
        log("source stopped; primary repository disabled to force offsite restore")

        # --- fresh target appliance ------------------------------------------
        target_dir = workdir / "target"
        target_dir.mkdir(parents=True, exist_ok=True)
        fresh_disk = target_dir / "target.img"
        run_cmd(
            [
                "qemu-img",
                "create",
                "-f",
                "raw",
                str(fresh_disk),
                fixture["target_size"],
            ],
            timeout=120,
        )
        target_vm = launch_vm(
            target_dir,
            fresh_disk,
            "raw",
            vars_src=OVMF_VARS,
            tpm_src=None,
            seed_tar=Path(fixture["seed"]),
            image=Path(fixture["image"]),
            install_boot=True,
            api_port=api_port,
            proxy=proxy,
            mem=mem,
            smp=smp,
            boot_timeout=min(timeout, 1800),
        )
        target_env = incus_env(target_dir, api_port)
        restore_started = time.time()
        restore = dr_run(
            target_env,
            [
                "restore",
                "--from",
                "offsite",
                "--host",
                "127.0.0.1",
                "--port",
                api_port,
                "--replace",
                "--run",
                "latest",
            ],
            timeout=args.restore_timeout or timeout,
        )
        restore_payload = last_json(restore.stdout)
        if not restore_payload.get("restored"):
            raise HarnessError(f"restore did not report success: {restore_payload}")
        log(f"full restore completed in {time.time() - restore_started:.1f}s")
        verified = verify_restored(target_env, args.full, token)
        summary["restore"] = {
            "duration_s": round(time.time() - restore_started, 1),
            "run_id": restore_payload.get("run_id"),
            "guests": restore_payload.get("guests"),
            **verified,
        }
        test_file_restore(target_env, workdir, token)
        test_guest_restore(
            target_env,
            api_port,
            token,
            args.guest_timeout or min(timeout, 3600),
        )
        # Re-check the rest of the stack after the per-guest restore.
        check_running(target_env, args.full)
        summary["checks"] = {
            "offline_enforced": True,
            "primary_repo_lost": True,
            "offsite_restore": True,
            "file_restore": True,
            "guest_restore": True,
            "rotate_flow": True,
            "internal_test_tls": True,
        }
        rc = 0
        log("offline DR acceptance PASSED")
    except Exception as exc:  # noqa: BLE001 - record any failure
        summary["error"] = str(exc)
        log(f"FAILURE: {exc}")
    finally:
        if source_vm is not None:
            stop_vm(source_vm)
        if target_vm is not None:
            stop_vm(target_vm)
        if sftp is not None:
            restore_authorized_keys(
                sftp["auth_keys"], sftp["original"], sftp["original_mode"]
            )
        summary["duration_s"] = round(time.time() - started, 1)
        summary["ended_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        cleanup_evidence(workdir, summary)
    return rc


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", required=True, help="IncusOS Wi-Fi test image")
    ap.add_argument("--full", action="store_true", help="include the full Hermes VM")
    ap.add_argument(
        "--prepare-fixture",
        action="store_true",
        help="build the installed fixture once (needs network on the builder)",
    )
    ap.add_argument("--force", action="store_true", help="rebuild an existing fixture")
    ap.add_argument("--fixture-dir", default=None)
    ap.add_argument("--workdir", default=None)
    ap.add_argument("--timeout", type=int, default=None)
    ap.add_argument("--fixture-timeout", type=int, default=None)
    ap.add_argument("--restore-timeout", type=int, default=None)
    ap.add_argument("--backup-timeout", type=int, default=None)
    ap.add_argument("--guest-timeout", type=int, default=None)
    ap.add_argument("--mem", default=None)
    ap.add_argument("--smp", default=None)
    ap.add_argument("--target-size", default=None)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.prepare_fixture:
            return prepare_fixture(args)
        return run_acceptance(args)
    except HarnessError as exc:
        log(f"ERROR: {exc}")
        return 1
    except subprocess.CalledProcessError as exc:
        log(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
