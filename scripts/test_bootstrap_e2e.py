#!/usr/bin/env python3
"""End-to-end test of the operator bootstrap against the QEMU Wi-Fi appliance.

Boots a test image with a special seed that keeps the VM running after install,
simulates tailnet ingress with a test-only veth named tailscale0, exposes the
host Incus API through a QEMU hostfwd on 127.0.0.1:8443, and runs the real
scripts/bootstrap.sh from the operator side. After bootstrap completes, it
verifies the management guest, service guests, management-certificate direct
API access, update-server HTTP, and reconciliation timer, then powers off QEMU
and records the evidence.
"""

import argparse
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import inject_seed
from test_e2e import (
    OVMF_CODE_SECBOOT,
    OVMF_VARS,
    find_qmp,
    has_install_complete_var,
    log,
    qmp_cmd,
    start_swtpm,
)


def operator_path() -> str:
    base = os.environ.get("PATH", "")
    extra = os.environ.get("INCUS_BIN_DIR")
    return f"{extra}:{base}" if extra else base


def make_bootstrap_seed(out_path: Path) -> None:
    base = out_path.with_suffix(".base.tar")
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/make_seed.py"),
            "--mode",
            "test-wifi",
            "--out",
            str(base),
        ],
        check=True,
        capture_output=True,
    )
    probe = (
        "poweroff: false\n"
        "reboot_once: false\n"
        "guest_test: false\n"
        "wifi_test: true\n"
        "ap_outage: false\n"
        "tailnet_test: true\n"
    )
    with tarfile.open(base, "r") as src, tarfile.open(out_path, "w") as dst:
        for member in src.getmembers():
            data = src.extractfile(member).read() if member.isfile() else b""
            if member.name == "probe.yaml":
                data = probe.encode()
                member.size = len(data)
            dst.addfile(member, io.BytesIO(data))
    base.unlink()


def write_operator_incus_conf(conf: Path, host: str, port: int) -> None:
    conf.mkdir(parents=True, exist_ok=True)
    (conf / "servercerts").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "keys/admin-client.key", conf / "client.key")
    shutil.copyfile(ROOT / "keys/admin-client.crt", conf / "client.crt")
    os.chmod(conf / "client.key", 0o600)
    out = subprocess.run(
        [
            "bash",
            "-c",
            f"echo | timeout 6 openssl s_client -connect {host}:{port} -servername {host} 2>/dev/null | openssl x509 -outform PEM",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if "BEGIN CERTIFICATE" not in out.stdout:
        raise RuntimeError("failed to fetch host TLS certificate")
    (conf / "servercerts/atlas.crt").write_text(out.stdout)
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


def api_ready(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            pass
    except OSError:
        return False
    try:
        write_operator_incus_conf(
            Path("/tmp") / f"probe-incus-{os.getpid()}", host, port
        )
        conf = Path("/tmp") / f"probe-incus-{os.getpid()}"
        env = os.environ.copy()
        env["PATH"] = operator_path()
        env["INCUS_CONF"] = str(conf)
        p = subprocess.run(
            ["incus", "info"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        shutil.rmtree(conf, ignore_errors=True)
        return p.returncode == 0
    except (OSError, RuntimeError, subprocess.SubprocessError):
        shutil.rmtree(Path("/tmp") / f"probe-incus-{os.getpid()}", ignore_errors=True)
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True)
    ap.add_argument("--workdir", default=None)
    ap.add_argument("--timeout", type=int, default=3600)
    ap.add_argument("--mem", default="8192")
    ap.add_argument("--smp", default="4")
    ap.add_argument("--target-size", default="70G")
    args = ap.parse_args()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    workdir = Path(
        args.workdir or (ROOT / "out/test-e2e" / f"bootstrap-{stamp}")
    ).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    log(f"workdir: {workdir}")

    seed = workdir / "bootstrap-test-seed.tar"
    make_bootstrap_seed(seed)
    log(f"prepared bootstrap test seed {seed.name}")

    src = Path(args.image).resolve()
    install_media = workdir / "install-media.img"
    shutil.copy2(src, install_media)
    inject_seed.inject(install_media, seed, 512)
    log("prepared install media")

    target = workdir / "target.img"
    subprocess.run(
        ["qemu-img", "create", "-f", "raw", str(target), args.target_size],
        check=True,
        capture_output=True,
    )
    vars_file = workdir / "ovmf_vars.fd"
    shutil.copy2(OVMF_VARS, vars_file)
    swtpm_sock, swtpm_pid = start_swtpm(workdir)
    log("swtpm started")

    qmp_sock = workdir / "qmp.sock"
    serial_log = workdir / "serial.log"
    qemu_log = workdir / "qemu.log"
    nic_mac = "52:54:00:aa:bb:cc"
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
        args.smp,
        "-m",
        args.mem,
        "-display",
        "none",
        "-serial",
        f"file:{serial_log}",
        "-qmp",
        f"unix:{qmp_sock},server=on,wait=off",
        "-drive",
        f"if=pflash,format=raw,readonly=on,file={OVMF_CODE_SECBOOT}",
        "-drive",
        f"if=pflash,format=raw,file={vars_file}",
        "-chardev",
        f"socket,id=chrtpm,path={swtpm_sock}",
        "-tpmdev",
        "emulator,id=tpm0,chardev=chrtpm",
        "-device",
        "tpm-crb,tpmdev=tpm0",
        "-drive",
        f"if=none,id=targetdrv,format=raw,file={target},cache=writeback,discard=unmap",
        "-device",
        "nvme,drive=targetdrv,serial=ATLAS-NVME-1,id=nvme0,bootindex=2",
        "-drive",
        f"if=none,id=usbdrv,format=raw,file={install_media},cache=writeback",
        "-device",
        "qemu-xhci,id=xhci",
        "-device",
        "usb-storage,bus=xhci.0,drive=usbdrv,id=usbstick,bootindex=1",
        "-netdev",
        "user,id=net0,hostfwd=tcp:127.0.0.1:8443-10.0.2.15:8443",
        "-device",
        f"virtio-net-pci,netdev=net0,mac={nic_mac}",
    ]
    qemu_out = open(qemu_log, "wb")  # noqa: SIM115 - kept open for the QEMU process lifetime
    log("starting QEMU")
    proc = subprocess.Popen(cmd, stdout=qemu_out, stderr=subprocess.STDOUT)
    qmp_f = None
    usb_detached = False
    start = time.time()
    bootstrap_log = workdir / "bootstrap.log"
    summary = {"workdir": str(workdir), "image": str(src)}
    rc = 1
    try:
        while proc.poll() is None:
            elapsed = time.time() - start
            if elapsed > args.timeout:
                raise RuntimeError(
                    f"timeout after {elapsed:.1f}s waiting for bootstrap"
                )
            if qmp_f is None and qmp_sock.exists():
                try:
                    _, qmp_f = find_qmp(qmp_sock)
                except OSError:
                    qmp_f = None
            if not usb_detached and has_install_complete_var(vars_file):
                log(f"install complete at {elapsed:.1f}s; detaching USB")
                if qmp_f is not None:
                    qmp_cmd(qmp_f, "device_del", {"id": "usbstick"})
                usb_detached = True
                break
            time.sleep(0.5)
        if not usb_detached:
            raise RuntimeError("QEMU exited before install completed")

        log("waiting for host Incus API via simulated tailnet (127.0.0.1:8443)")
        api_wait_start = time.time()
        while time.time() - api_wait_start < 900:
            if proc.poll() is not None:
                raise RuntimeError("QEMU exited while waiting for Incus API")
            if api_ready("127.0.0.1", 8443):
                break
            time.sleep(5)
        else:
            raise RuntimeError("host Incus API did not become reachable")
        log(f"host API reachable after {time.time() - api_wait_start:.1f}s")
        time.sleep(15)

        test_site_env = workdir / "site.env"
        text = (ROOT / "site.env").read_text()
        if "ENABLE_HERMES" not in text:
            text += "\nENABLE_HERMES=false\n"
        test_site_env.write_text(text)
        test_desec = workdir / "desec-token"
        test_desec.write_text("test-only-placeholder-token\n")
        os.chmod(test_desec, 0o600)
        test_mirror = workdir / "update-mirror"
        test_mirror.mkdir(exist_ok=True)
        (test_mirror / "index.html").write_text("bootstrap test update mirror\n")
        (test_mirror / "index.json").write_text("{}\n")

        env = os.environ.copy()
        env["PATH"] = f"{ROOT}/scripts:{operator_path()}"
        cmd_bootstrap = [
            "bash",
            str(ROOT / "scripts/bootstrap.sh"),
            "--host",
            "127.0.0.1",
            "--site-env",
            str(test_site_env),
            "--desec-token",
            str(test_desec),
            "--caddy-bin",
            str(ROOT / "out/artifacts/caddy"),
            "--update-mirror",
            str(test_mirror),
        ]
        log("running operator bootstrap: " + " ".join(cmd_bootstrap))
        log_path = bootstrap_log
        with open(log_path, "w") as logf:
            p = subprocess.run(
                cmd_bootstrap,
                env=env,
                stdout=logf,
                stderr=subprocess.STDOUT,
                timeout=args.timeout,
                check=False,
            )
        log(f"operator bootstrap exited rc={p.returncode}")
        summary["bootstrap_rc"] = p.returncode
        if p.returncode != 0:
            raise RuntimeError(f"bootstrap failed rc={p.returncode}; see {log_path}")

        # Verify via a fresh operator Incus config.
        conf = workdir / "verify-incus-conf"
        write_operator_incus_conf(conf, "127.0.0.1", 8443)
        env["INCUS_CONF"] = str(conf)
        verify = {}

        out = subprocess.run(
            ["incus", "list", "--format", "json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if out.returncode != 0:
            raise RuntimeError(f"incus list failed: {out.stderr}")
        instances = json.loads(out.stdout)
        names = sorted(i.get("name") for i in instances)
        states = {i["name"]: i.get("status") for i in instances}
        verify["instances"] = names
        verify["states"] = states
        expected = {"mgmt", "update-server", "caddy", "test-app"}
        if not expected.issubset(set(names)):
            raise RuntimeError(f"missing guests: expected {expected}, got {names}")
        if any(states.get(n) != "Running" for n in expected):
            raise RuntimeError(f"not all guests running: {states}")
        if "hermes" in names:
            raise RuntimeError(
                "hermes unexpectedly deployed in ENABLE_HERMES=false test"
            )

        checks = {
            "mgmt_direct_incus": [
                "incus",
                "exec",
                "mgmt",
                "--",
                "incus",
                "list",
                "--format",
                "csv",
            ],
            "mgmt_marker": [
                "incus",
                "exec",
                "mgmt",
                "--",
                "cat",
                "/srv/homelab/out/bootstrap-complete.json",
            ],
            "mgmt_timer": [
                "incus",
                "exec",
                "mgmt",
                "--",
                "systemctl",
                "is-active",
                "homelab-reconcile.timer",
            ],
            "update_server_http": [
                "incus",
                "exec",
                "mgmt",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "http://10.10.0.3:8080/os/",
            ],
        }
        for key, c in checks.items():
            r = subprocess.run(
                c, env=env, capture_output=True, text=True, timeout=90, check=False
            )
            verify[key] = {
                "rc": r.returncode,
                "out": r.stdout.strip()[-500:],
                "err": r.stderr.strip()[-500:],
            }
            log(
                f"check {key}: rc={r.returncode} out={r.stdout.strip()[:160]!r} err={r.stderr.strip()[:160]!r}"
            )
        if (
            verify["mgmt_direct_incus"]["rc"] != 0
            or "update-server" not in verify["mgmt_direct_incus"]["out"]
        ):
            raise RuntimeError("management guest direct Incus API check failed")
        if verify["mgmt_timer"]["rc"] != 0 or verify["mgmt_timer"]["out"] != "active":
            raise RuntimeError("reconciliation timer not active")
        if verify["update_server_http"]["rc"] != 0:
            raise RuntimeError("update-server HTTP check failed")
        if (
            verify["mgmt_marker"]["rc"] != 0
            or '"state": "complete"' not in verify["mgmt_marker"]["out"]
        ):
            raise RuntimeError("bootstrap completion marker missing")

        summary["verify"] = verify
        rc = 0
        log("operator bootstrap end-to-end verification PASSED")

        # Flush guests before stopping QEMU.
        for name in sorted(expected):
            subprocess.run(
                ["incus", "exec", "-T", name, "--", "sync"],
                env=env,
                capture_output=True,
                timeout=60,
                check=False,
            )
        summary["serial_log"] = str(serial_log)
    except Exception as exc:  # noqa: BLE001 - record any test failure
        summary["error"] = str(exc)
        log(f"FAILURE: {exc}")
    finally:
        try:
            if qmp_f is not None:
                qmp_cmd(qmp_f, "quit")
        except (OSError, ValueError):
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
        qemu_out.close()
        try:
            os.kill(int(swtpm_pid.read_text().strip()), 15)
        except (OSError, ValueError):
            pass
        summary["duration_s"] = round(time.time() - start, 1)
        (workdir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        outdir = ROOT / "out/evidence"
        outdir.mkdir(exist_ok=True)
        shutil.copyfile(workdir / "summary.json", outdir / "bootstrap-e2e-summary.json")
        if bootstrap_log.exists():
            shutil.copyfile(bootstrap_log, outdir / "bootstrap-e2e.log")
        if serial_log.exists():
            shutil.copyfile(serial_log, outdir / "bootstrap-e2e-serial.log")
    return rc


if __name__ == "__main__":
    sys.exit(main())
