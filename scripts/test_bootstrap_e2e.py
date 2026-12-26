#!/usr/bin/env python3
"""End-to-end test of the operator bootstrap against the QEMU Wi-Fi appliance.

Boots a test image with a special seed that keeps the VM running after install,
simulates tailnet ingress with a test-only veth named _tailscale0, exposes the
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
    read_esp_file,
    start_swtpm,
)

# Checks the in-guest probe must report PASS for the combined
# bootstrap + A/B OS update + gpu-support + rollback run.
REQUIRED_UPDATE_CHECKS = [
    "update_boot1_version",
    "update_boot1_needs_reboot",
    "update_boot1_os_staged",
    "update_boot1_alternate",
    "update_boot1_update_downloaded",
    "update_boot1_uki_present",
    "update_boot1_gpusupport_v1",
    "update_boot1_gpusupport_v2_staged",
    "update_boot1_gpusupport_downloaded",
    "update_boot1_mirror_reachable",
    "update_boot2_version",
    "update_boot2_alternate",
    "update_boot2_up_to_date",
    "update_boot2_gpusupport_v2",
    "update_boot2_gpusupport_sysext",
    "update_boot2_gpu_modules",
    "update_boot2_uki_hidden",
    "update_boot3_version",
    "update_boot3_next",
    "update_boot3_backup_mode",
    "update_boot3_gpusupport_v1",
    "update_boot3_status",
    "update_boot3_no_reupgrade",
    "update_boot3_problematic_skipped",
    "update_boot3_uki_restored",
    "update_boot4_version",
    "update_boot4_alternate",
    "update_boot4_up_to_date",
    "update_boot4_gpusupport_v2",
]


def operator_path() -> str:
    base = os.environ.get("PATH", "")
    extra = os.environ.get("INCUS_BIN_DIR")
    return f"{extra}:{base}" if extra else base


def make_bootstrap_seed(
    out_path: Path,
    update_v1: str | None = None,
    update_v2: str | None = None,
    site_env: str | None = None,
) -> None:
    base = out_path.with_suffix(".base.tar")
    seed_env = os.environ.copy()
    seed_env["TEST_UPDATE_SERVER_URL"] = "http://10.10.0.3:8080/os"
    seed_cmd = [
        sys.executable,
        str(ROOT / "scripts" / "make_seed.py"),
        "--mode",
        "test-wifi",
        "--out",
        str(base),
    ]
    if site_env:
        seed_cmd += ["--site-env", str(site_env)]
    subprocess.run(
        seed_cmd,
        env=seed_env,
        check=True,
        capture_output=True,
    )
    probe_lines = [
        "poweroff: false",
        "reboot_once: false",
        "guest_test: false",
        "wifi_test: true",
        "ap_outage: false",
        "tailnet_test: true",
    ]
    update_yaml = None
    if update_v2:
        probe_lines += [
            "update_test: true",
            f"update_v1: {update_v1}",
            f"update_v2: {update_v2}",
            "update_wait_url: http://10.10.0.3:8080/os/index.sjson",
        ]
        # Trigger the update check from the probe once the signed mirror has
        # been staged into the update-server guest; do not check at startup.
        update_yaml = (
            'version: "1"\n'
            "auto_reboot: false\n"
            "channel: custom\n"
            "check_frequency: 6h\n"
            "skip_startup_check: true\n"
        )
    probe = "\n".join(probe_lines) + "\n"
    with tarfile.open(base, "r") as src, tarfile.open(out_path, "w") as dst:
        for member in src.getmembers():
            data = src.extractfile(member).read() if member.isfile() else b""
            if member.name == "probe.yaml":
                data = probe.encode()
                member.size = len(data)
            elif member.name == "update.yaml" and update_yaml is not None:
                data = update_yaml.encode()
                member.size = len(data)
            dst.addfile(member, io.BytesIO(data))
    base.unlink()


def stage_update_mirror(env: dict, mirror: Path, timeout: int = 1200) -> None:
    """Copy the signed mirror into the update-server guest over the Incus API."""
    files = sorted(p for p in mirror.rglob("*") if p.is_file())
    total = 0
    start = time.time()
    for path in files:
        rel = path.relative_to(mirror)
        dest = f"update-server/srv/update-mirror/os/{rel.as_posix()}"
        r = subprocess.run(
            ["incus", "file", "push", "-p", str(path), dest],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if r.returncode != 0:
            raise RuntimeError(
                f"staging {rel} into update-server failed rc={r.returncode}: "
                f"{r.stderr.strip()[-500:]}"
            )
        total += path.stat().st_size
    log(
        f"staged signed update mirror ({mirror}, {len(files)} files, "
        f"{total / 1e9:.2f} GB) into update-server in {time.time() - start:.1f}s"
    )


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
    ap.add_argument(
        "--full",
        action="store_true",
        help="Full simulated deployment: Hermes VM, signed mirror, deep checks",
    )
    ap.add_argument(
        "--real-acme",
        action="store_true",
        help="Use the real deSEC token and verify a Let's Encrypt staging certificate",
    )
    ap.add_argument("--timeout", type=int, default=None)
    ap.add_argument("--mem", default=None)
    ap.add_argument("--smp", default=None)
    ap.add_argument("--target-size", default=None)
    ap.add_argument("--update-mirror", default=None)
    ap.add_argument("--site-env", default=None)
    ap.add_argument(
        "--skip-update-mirror-checks",
        action="store_true",
        help="Use a placeholder update mirror even with --full (DR fixture prep)",
    )
    ap.add_argument(
        "--update-v1",
        default=None,
        help="Running OS version for the combined A/B update + rollback test",
    )
    ap.add_argument(
        "--update-v2",
        default=None,
        help="Published OS version in --update-mirror to update to",
    )
    args = ap.parse_args()
    if bool(args.update_v1) != bool(args.update_v2):
        ap.error("--update-v1 and --update-v2 must be given together")
    update_test = args.update_v2 is not None
    if update_test and args.full:
        ap.error("--update-v1/--update-v2 cannot be combined with --full")
    if args.timeout is None:
        args.timeout = 7200 if args.full else (5400 if update_test else 3600)
    if args.mem is None:
        args.mem = "12288" if args.full else "8192"
    if args.smp is None:
        args.smp = "6" if args.full else "4"
    if args.target_size is None:
        args.target_size = "110G" if args.full else "70G"

    stamp = time.strftime("%Y%m%d-%H%M%S")
    workdir = Path(
        args.workdir or (ROOT / "out/test-e2e" / f"bootstrap-{stamp}")
    ).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    log(f"workdir: {workdir}")

    seed = workdir / "bootstrap-test-seed.tar"
    make_bootstrap_seed(
        seed,
        update_v1=args.update_v1 if update_test else None,
        update_v2=args.update_v2 if update_test else None,
        site_env=args.site_env,
    )
    log(f"prepared bootstrap test seed {seed.name}")

    src = Path(args.image).resolve()
    install_media = workdir / "install-media.img"
    shutil.copy2(src, install_media)
    inject_seed.inject(install_media, seed, 512)
    os.sync()
    for cached_file in (src, install_media):
        try:
            with open(cached_file, "rb") as fh:
                os.posix_fadvise(fh.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass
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
        f"if=none,id=targetdrv,format=raw,file={target},cache=none,aio=io_uring,discard=unmap",
        "-device",
        "nvme,drive=targetdrv,serial=ATLAS-NVME-1,id=nvme0,bootindex=2",
        "-drive",
        f"if=none,id=usbdrv,format=raw,file={install_media},cache=none",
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
        text = (Path(args.site_env) if args.site_env else ROOT / "site.env").read_text()
        lines = [
            line
            for line in text.splitlines()
            if not line.startswith(("ENABLE_HERMES=", "HERMES_ANSIBLE_CONNECTION="))
        ]
        if args.full:
            lines.append("ENABLE_HERMES=true")
            # QEMU operator has no simulated tailnet route to 10.10.0.40; use
            # the Incus VM agent for Ansible and verify SSH separately from mgmt.
            lines.append("HERMES_ANSIBLE_CONNECTION=incus")
        else:
            lines.append("ENABLE_HERMES=false")
        test_site_env.write_text("\n".join(lines) + "\n")
        site_values = dict(
            line.split("=", 1)
            for line in lines
            if "=" in line and not line.startswith("#")
        )
        lab_domain = site_values.get("LAB_DOMAIN", "lab.example.com")
        internal_acme = site_values.get("CADDY_ACME_MODE") == "internal"
        if args.real_acme:
            test_desec = ROOT / "secrets" / "desec-token"
            if not test_desec.is_file() or test_desec.stat().st_size < 10:
                raise RuntimeError(f"real ACME test requires {test_desec}")
            summary["real_acme"] = True
            log("using real deSEC token for Let's Encrypt staging test")
        else:
            test_desec = workdir / "desec-token"
            test_desec.write_text("test-only-placeholder-token\n")
            os.chmod(test_desec, 0o600)
        update_mirror = None
        real_mirror = update_test or (args.full and not args.skip_update_mirror_checks)
        if real_mirror:
            update_mirror = Path(
                args.update_mirror or (ROOT / "out/update-mirror")
            ).resolve()
            if (
                not (update_mirror / "index.json").is_file()
                or not (update_mirror / "index.sjson").is_file()
            ):
                raise RuntimeError(
                    f"a signed update mirror is required at {update_mirror}"
                )
            if update_test and not (update_mirror / args.update_v2).is_dir():
                raise RuntimeError(
                    f"update mirror {update_mirror} does not contain version "
                    f"{args.update_v2}"
                )
        if real_mirror:
            test_mirror = update_mirror
            summary["update_mirror"] = str(test_mirror)
            log(f"using real signed update mirror {test_mirror}")
        else:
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

        # Starting the reconcile timer after OnBootSec has elapsed fires it
        # immediately (Persistent=true). Wait for that first run to finish so
        # the explicit reconcile probe below does not race its lock.
        deadline = time.time() + 600
        while time.time() < deadline:
            p = subprocess.run(
                [
                    "incus",
                    "exec",
                    "-T",
                    "mgmt",
                    "--",
                    "cat",
                    "/var/lib/homelab/reconcile-status.json",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if p.returncode == 0:
                try:
                    st = json.loads(p.stdout)
                except json.JSONDecodeError:
                    st = {}
                if st.get("state") == "healthy":
                    break
            time.sleep(5)
        else:
            raise RuntimeError(
                "reconciliation triggered by timer start did not become healthy"
            )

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
        expected = {"mgmt", "update-server", "caddy", "dns", "test-app"}
        if args.full:
            expected.add("hermes")
        if not expected.issubset(set(names)):
            raise RuntimeError(f"missing guests: expected {expected}, got {names}")
        if any(states.get(n) != "Running" for n in expected):
            raise RuntimeError(f"not all guests running: {states}")
        if not args.full and "hermes" in names:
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
            "dns_service": [
                "incus",
                "exec",
                "dns",
                "--",
                "systemctl",
                "is-active",
                "homelab-dns",
            ],
            "dns_query_caddy": [
                "incus",
                "exec",
                "dns",
                "--",
                "dig",
                "+short",
                "@127.0.0.1",
                f"caddy.{lab_domain}",
                "A",
            ],
            "dns_query_wildcard": [
                "incus",
                "exec",
                "dns",
                "--",
                "dig",
                "+short",
                "@127.0.0.1",
                f"wildcard-probe.{lab_domain}",
                "A",
            ],
            "dns_query_hermes_ssh": [
                "incus",
                "exec",
                "dns",
                "--",
                "dig",
                "+short",
                "@127.0.0.1",
                f"hermes-ssh.{lab_domain}",
                "A",
            ],
            "dns_query_hermes_vnc": [
                "incus",
                "exec",
                "dns",
                "--",
                "dig",
                "+short",
                "@127.0.0.1",
                f"hermes-vnc.{lab_domain}",
                "A",
            ],
            "caddy_service": [
                "incus",
                "exec",
                "caddy",
                "--",
                "systemctl",
                "is-active",
                "caddy",
            ],
            "caddy_listener": ["incus", "exec", "caddy", "--", "ss", "-ltn"],
            "caddy_http_redirect": [
                "incus",
                "exec",
                "caddy",
                "--",
                "curl",
                "-sS",
                "--max-time",
                "5",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code} %{redirect_url}",
                "-H",
                f"Host: caddy.{lab_domain}",
                "http://127.0.0.1/",
            ],
            "caddy_desec_module": [
                "incus",
                "exec",
                "caddy",
                "--",
                "bash",
                "-c",
                "/usr/local/bin/caddy list-modules | grep -qx dns.providers.desec",
            ],
            "caddy_to_test_app": [
                "incus",
                "exec",
                "caddy",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "http://10.10.0.60:8080/",
            ],
            "mgmt_test_app_blocked": [
                "incus",
                "exec",
                "mgmt",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "3",
                "http://10.10.0.60:8080/",
            ],
            "mgmt_health": [
                "incus",
                "exec",
                "mgmt",
                "--",
                "python3",
                "/srv/homelab/scripts/health_checks.py",
            ],
            "mgmt_reconcile": [
                "incus",
                "exec",
                "mgmt",
                "--",
                "python3",
                "/srv/homelab/scripts/reconcile.py",
                "--once",
                "--force-plan",
            ],
            "mgmt_reconcile_status": [
                "incus",
                "exec",
                "mgmt",
                "--",
                "cat",
                "/var/lib/homelab/reconcile-status.json",
            ],
        }
        if args.real_acme:
            checks.update(
                {
                    "caddy_https_wait": [
                        "incus",
                        "exec",
                        "caddy",
                        "--",
                        "bash",
                        "-c",
                        (
                            "for i in $(seq 1 150); do "
                            f"if curl -k -fsS --max-time 5 --resolve caddy.{lab_domain}:443:127.0.0.1 "
                            f"https://caddy.{lab_domain}/ >/dev/null 2>&1; then exit 0; fi; "
                            "sleep 2; done; exit 1"
                        ),
                    ],
                    "caddy_https_static": [
                        "incus",
                        "exec",
                        "caddy",
                        "--",
                        "curl",
                        "-k",
                        "-fsS",
                        "--max-time",
                        "15",
                        "--resolve",
                        f"caddy.{lab_domain}:443:127.0.0.1",
                        f"https://caddy.{lab_domain}/",
                    ],
                    "caddy_https_backend": [
                        "incus",
                        "exec",
                        "caddy",
                        "--",
                        "curl",
                        "-k",
                        "-fsS",
                        "--max-time",
                        "15",
                        "--resolve",
                        f"test.{lab_domain}:443:127.0.0.1",
                        f"https://test.{lab_domain}/",
                    ],
                    "caddy_staging_cert": [
                        "incus",
                        "exec",
                        "caddy",
                        "--",
                        "bash",
                        "-c",
                        (
                            "echo | openssl s_client -connect 127.0.0.1:443 "
                            f"-servername caddy.{lab_domain} 2>/dev/null "
                            "| openssl x509 -noout -subject -issuer "
                            "-ext subjectAltName"
                        ),
                    ],
                }
            )
        if args.full:
            checks.update(
                {
                    "update_server_signed_index": [
                        "incus",
                        "exec",
                        "mgmt",
                        "--",
                        "curl",
                        "-fsS",
                        "--max-time",
                        "5",
                        "http://10.10.0.3:8080/os/index.json",
                    ],
                    "update_server_signed_smime": [
                        "incus",
                        "exec",
                        "mgmt",
                        "--",
                        "curl",
                        "-fsS",
                        "--max-time",
                        "5",
                        "http://10.10.0.3:8080/os/index.sjson",
                    ],
                    "hermes_ssh_active": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "systemctl",
                        "is-active",
                        "ssh",
                    ],
                    "hermes_vnc_active": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "systemctl",
                        "is-active",
                        "hermes-vnc",
                    ],
                    "hermes_ports": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "ss",
                        "-ltn",
                    ],
                    "hermes_agent_installed": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "test",
                        "-f",
                        "/home/hermes/.hermes/.homelab-installed",
                    ],
                    "hermes_pm_doctor": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "su",
                        "-s",
                        "/bin/bash",
                        "hermes",
                        "-c",
                        "/home/hermes/.local/bin/hermes pm doctor",
                    ],
                    "hermes_computer_use_status": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "su",
                        "-s",
                        "/bin/bash",
                        "hermes",
                        "-c",
                        "/home/hermes/.local/bin/hermes computer-use status",
                    ],
                    "hermes_computer_use_doctor": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "su",
                        "-s",
                        "/bin/bash",
                        "hermes",
                        "-c",
                        (
                            'export XDG_RUNTIME_DIR="/run/user/$(id -u)" '
                            'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus" '
                            "DISPLAY=:1 XAUTHORITY=/home/hermes/.Xauthority; "
                            "/home/hermes/.local/bin/hermes computer-use doctor"
                        ),
                    ],
                    "hermes_screen_ready": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "su",
                        "-s",
                        "/bin/bash",
                        "hermes",
                        "-c",
                        (
                            "/home/hermes/.local/bin/hermes computer-use screen status --json "
                            "| grep -q '\"installed\": true'"
                        ),
                    ],
                    "hermes_chromium_headless": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "su",
                        "-s",
                        "/bin/bash",
                        "hermes",
                        "-c",
                        (
                            "CH=$(ls -d /home/hermes/.hermes/tools/chromium-*/chrome-linux*/chrome 2>/dev/null | head -1); "
                            'echo "chrome=$CH"; [ -x "$CH" ] || exit 1; '
                            '"$CH" --headless=new --no-first-run --disable-gpu --disable-dev-shm-usage '
                            '--dump-dom "data:text/html,<h1>hermes-chrome-ok</h1>" 2>/tmp/chrome-headless.log '
                            "| grep -q hermes-chrome-ok"
                        ),
                    ],
                    "hermes_chromium_headed": [
                        "incus",
                        "exec",
                        "hermes",
                        "--",
                        "su",
                        "-s",
                        "/bin/bash",
                        "hermes",
                        "-c",
                        (
                            'export XDG_RUNTIME_DIR="/run/user/$(id -u)" '
                            'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus" '
                            "DISPLAY=:1 XAUTHORITY=/home/hermes/.Xauthority; "
                            "CH=$(ls -d /home/hermes/.hermes/tools/chromium-*/chrome-linux*/chrome 2>/dev/null | head -1); "
                            '[ -x "$CH" ] || exit 1; '
                            "/bin/rm -rf /tmp/chrome-headed-profile; "
                            '"$CH" --no-first-run --no-default-browser-check '
                            "--user-data-dir=/tmp/chrome-headed-profile --window-size=900,600 "
                            '"data:text/html,<h1>hermes-chrome-ok</h1>" >/tmp/chrome-headed.log 2>&1 & '
                            "pid=$!; ok=0; "
                            "for i in $(seq 1 20); do sleep 1; "
                            'if xwininfo -root -tree 2>/dev/null | grep -qi "chrom"; then ok=1; break; fi; done; '
                            "kill $pid 2>/dev/null; wait $pid 2>/dev/null; "
                            '[ "$ok" = "1" ] || { tail -20 /tmp/chrome-headed.log; exit 1; }'
                        ),
                    ],
                    "hermes_webapp_status": [
                        "incus",
                        "exec",
                        "caddy",
                        "--",
                        "curl",
                        "-fsS",
                        "--max-time",
                        "10",
                        "http://10.10.0.40:9120/api/status",
                    ],
                    "hermes_webapp_login_page": [
                        "incus",
                        "exec",
                        "caddy",
                        "--",
                        "curl",
                        "-fsS",
                        "--max-time",
                        "10",
                        "-o",
                        "/dev/null",
                        "-w",
                        "%{http_code}",
                        "http://10.10.0.40:9120/login",
                    ],
                    "hermes_ssh_from_mgmt": [
                        "incus",
                        "exec",
                        "mgmt",
                        "--",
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
                }
            )
        timeouts = {
            "mgmt_reconcile": 300,
            "mgmt_health": 180,
            "caddy_https_wait": 330,
            "hermes_pm_doctor": 360,
            "hermes_computer_use_doctor": 240,
            "hermes_chromium_headed": 180,
        }
        for key, c in checks.items():
            r = subprocess.run(
                c,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeouts.get(key, 90),
                check=False,
            )
            verify[key] = {
                "rc": r.returncode,
                "out": r.stdout.strip()[-20000:],
                "err": r.stderr.strip()[-1000:],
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
        if verify["dns_service"]["rc"] != 0 or verify["dns_service"]["out"] != "active":
            raise RuntimeError("tailnet DNS service is not active")
        for key in ("dns_query_caddy", "dns_query_wildcard"):
            if verify[key]["rc"] != 0 or "10.10.0.10" not in verify[key]["out"].split():
                raise RuntimeError(f"tailnet DNS query check failed: {key}")
        for key in ("dns_query_hermes_ssh", "dns_query_hermes_vnc"):
            if verify[key]["rc"] != 0 or "10.10.0.40" not in verify[key]["out"].split():
                raise RuntimeError(f"tailnet DNS record check failed: {key}")
        if (
            verify["mgmt_marker"]["rc"] != 0
            or '"state": "complete"' not in verify["mgmt_marker"]["out"]
        ):
            raise RuntimeError("bootstrap completion marker missing")
        if (
            verify["caddy_service"]["rc"] != 0
            or verify["caddy_service"]["out"] != "active"
        ):
            raise RuntimeError("Caddy service is not active")
        if (
            verify["caddy_listener"]["rc"] != 0
            or ":443 " not in verify["caddy_listener"]["out"]
            or ":80 " not in verify["caddy_listener"]["out"]
        ):
            raise RuntimeError("Caddy listener check failed")
        if (
            verify["caddy_http_redirect"]["rc"] != 0
            or "301" not in verify["caddy_http_redirect"]["out"]
            or f"https://caddy.{lab_domain}/"
            not in verify["caddy_http_redirect"]["out"]
        ):
            raise RuntimeError("Caddy HTTP to HTTPS redirect check failed")
        if verify["caddy_desec_module"]["rc"] != 0:
            raise RuntimeError("Caddy deSEC DNS module check failed")
        if (
            verify["caddy_to_test_app"]["rc"] != 0
            or "Homelab HTTPS ingress test: OK"
            not in verify["caddy_to_test_app"]["out"]
        ):
            raise RuntimeError("Caddy to test-app backend check failed")
        if verify["mgmt_test_app_blocked"]["rc"] == 0:
            raise RuntimeError("management guest unexpectedly reached test-app backend")
        if verify["mgmt_reconcile"]["rc"] != 0:
            raise RuntimeError("reconciliation run on management guest failed")
        if verify["mgmt_reconcile_status"]["rc"] != 0:
            raise RuntimeError("reconciliation status missing")
        reconcile_status = json.loads(verify["mgmt_reconcile_status"]["out"])
        verify["reconcile_status_state"] = reconcile_status.get("state")
        if reconcile_status.get("state") != "healthy":
            raise RuntimeError(f"reconciliation status not healthy: {reconcile_status}")
        try:
            health = json.loads(verify["mgmt_health"]["out"])
        except json.JSONDecodeError as exc:
            raise RuntimeError("health checks did not return JSON") from exc
        verify["health_all_pass"] = all(
            v == "pass" for v in health.values() if isinstance(v, str)
        )
        if verify["mgmt_health"]["rc"] != 0 or not verify["health_all_pass"]:
            raise RuntimeError(f"health checks failed: {health}")
        if args.real_acme:
            if verify["caddy_https_wait"]["rc"] != 0:
                raise RuntimeError(
                    "Caddy did not obtain a Let's Encrypt staging certificate"
                )
            if (
                verify["caddy_https_static"]["rc"] != 0
                or "Homelab Caddy HTTPS ingress: OK"
                not in verify["caddy_https_static"]["out"]
            ):
                raise RuntimeError("Caddy HTTPS static route check failed")
            if (
                verify["caddy_https_backend"]["rc"] != 0
                or "Homelab HTTPS ingress test: OK"
                not in verify["caddy_https_backend"]["out"]
            ):
                raise RuntimeError("Caddy HTTPS backend route check failed")
            if internal_acme:
                if (
                    verify["caddy_staging_cert"]["rc"] != 0
                    or f"*.{lab_domain}" not in verify["caddy_staging_cert"]["out"]
                ):
                    raise RuntimeError(
                        "Caddy internal certificate subject check failed"
                    )
            elif (
                verify["caddy_staging_cert"]["rc"] != 0
                or "STAGING" not in verify["caddy_staging_cert"]["out"]
                or f"*.{lab_domain}" not in verify["caddy_staging_cert"]["out"]
            ):
                raise RuntimeError(
                    "Caddy staging certificate issuer/subject check failed"
                )
        if args.full and not args.skip_update_mirror_checks:
            if (
                verify["update_server_signed_index"]["rc"] != 0
                or '"custom"' not in verify["update_server_signed_index"]["out"]
                or '"updates"' not in verify["update_server_signed_index"]["out"]
            ):
                raise RuntimeError("signed update index check failed")
            if (
                verify["update_server_signed_smime"]["rc"] != 0
                or "multipart/signed" not in verify["update_server_signed_smime"]["out"]
            ):
                raise RuntimeError("signed update index S/MIME envelope missing")
        if args.full:
            for key in (
                "hermes_ssh_active",
                "hermes_vnc_active",
                "hermes_agent_installed",
                "hermes_pm_doctor",
                "hermes_computer_use_status",
                "hermes_computer_use_doctor",
                "hermes_screen_ready",
                "hermes_chromium_headless",
                "hermes_chromium_headed",
            ):
                if verify[key]["rc"] != 0:
                    raise RuntimeError(f"Hermes check failed: {key}")
            if (
                "✓ chromium" not in verify["hermes_pm_doctor"]["out"]
                or "✓ cua-driver" not in verify["hermes_pm_doctor"]["out"]
            ):
                raise RuntimeError(
                    "Hermes full feature set missing (chromium/cua-driver): "
                    f"{verify['hermes_pm_doctor']['out'][-1000:]}"
                )
            if (
                "cua-driver: installed"
                not in verify["hermes_computer_use_status"]["out"]
            ):
                raise RuntimeError("cua-driver is not installed in the Hermes guest")
            try:
                webapp_status = json.loads(verify["hermes_webapp_status"]["out"])
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    "Hermes webapp /api/status did not return JSON"
                ) from exc
            if (
                verify["hermes_webapp_status"]["rc"] != 0
                or not webapp_status.get("gateway_running")
                or not webapp_status.get("auth_required")
            ):
                raise RuntimeError(
                    f"Hermes webapp status check failed: {webapp_status}"
                )
            if (
                verify["hermes_webapp_login_page"]["rc"] != 0
                or verify["hermes_webapp_login_page"]["out"] != "200"
            ):
                raise RuntimeError("Hermes webapp login page did not return 200")
            if (
                ":22 " not in verify["hermes_ports"]["out"]
                or ":5900 " not in verify["hermes_ports"]["out"]
            ):
                raise RuntimeError("Hermes SSH/VNC listeners missing")
            if (
                verify["hermes_ssh_from_mgmt"]["rc"] != 0
                or verify["hermes_ssh_from_mgmt"]["out"] != "hermes"
            ):
                raise RuntimeError("SSH from mgmt to Hermes VM failed")

        summary["verify"] = verify
        log("operator bootstrap end-to-end verification PASSED")
        if update_test:
            assert update_mirror is not None
            # Stage the signed mirror into the update-server guest now that
            # bootstrap is verified. The in-guest probe waits for
            # /os/index.sjson from the host, then drives the A/B update,
            # gpu-support update and rollback sequence through three reboots
            # and finally powers off.
            stage_update_mirror(env, update_mirror)
            log("waiting for host update/rollback sequence to finish and power off")
            wait_start = time.time()
            while proc.poll() is None:
                if time.time() - wait_start > 1800:
                    raise RuntimeError(
                        "timeout waiting for update/rollback sequence to power off"
                    )
                time.sleep(2)
            log(
                f"QEMU exited rc={proc.returncode} "
                f"{time.time() - wait_start:.1f}s after mirror staging"
            )
            results_text = read_esp_file(target, "incusos-test-results.txt") or ""
            (workdir / "update-results.txt").write_text(results_text)
            results = []
            boots = 0
            done = False
            for line in results_text.splitlines():
                parts = line.split()
                if not parts:
                    continue
                if parts[0] == "BOOT":
                    boots += 1
                elif parts[0] == "DONE":
                    done = True
                elif parts[0] == "RESULT" and len(parts) >= 3:
                    results.append(parts)
            failed = [r for r in results if r[2] == "FAIL"]
            seen = {r[1] for r in results}
            missing = [c for c in REQUIRED_UPDATE_CHECKS if c not in seen]
            update_ok = (
                bool(results_text)
                and done
                and boots >= 4
                and not failed
                and not missing
            )
            summary["update"] = {
                "v1": args.update_v1,
                "v2": args.update_v2,
                "mirror": str(update_mirror),
                "boots": boots,
                "results": len(results),
                "failed": [" ".join(r) for r in failed],
                "missing": missing,
                "done": done,
                "ok": update_ok,
            }
            if not update_ok:
                raise RuntimeError(
                    f"update/rollback checks failed: failed={failed[:5]} "
                    f"missing={missing[:5]} boots={boots} done={done}"
                )
            log(f"update/rollback E2E PASSED: boots={boots} results={len(results)}")
            rc = 0
        else:
            rc = 0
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
        if (workdir / "update-results.txt").exists():
            shutil.copyfile(
                workdir / "update-results.txt", outdir / "bootstrap-update-results.txt"
            )
        if bootstrap_log.exists():
            shutil.copyfile(bootstrap_log, outdir / "bootstrap-e2e.log")
        if serial_log.exists():
            shutil.copyfile(serial_log, outdir / "bootstrap-e2e-serial.log")
    return rc


if __name__ == "__main__":
    sys.exit(main())
