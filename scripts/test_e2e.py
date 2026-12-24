#!/usr/bin/env python3
"""End-to-end QEMU test harness for the Wi-Fi IncusOS appliance.

Boots the install image (with a test seed) as a USB disk, installs unattended to
an emulated NVMe disk, then lets the in-guest probe (test images only) run its
checks across two boots (initial boot + persistence reboot) and power off.
Collects results from the ESP and asserts expected checks passed.
"""

import argparse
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

import gpt
import inject_seed

OVMF_CODE = "/usr/share/OVMF/OVMF_CODE_4M.fd"
OVMF_CODE_SECBOOT = "/usr/share/OVMF/OVMF_CODE_4M.secboot.fd"
OVMF_VARS = "/usr/share/OVMF/OVMF_VARS_4M.fd"
TOOLS = Path.home() / ".local/tools"
_LOCAL_SWTPM = TOOLS / "usr/bin/swtpm"
if os.environ.get("SWTPM_BIN"):
    SWTPM = Path(os.environ["SWTPM_BIN"])
elif _LOCAL_SWTPM.exists():
    SWTPM = _LOCAL_SWTPM
else:
    SWTPM = Path(shutil.which("swtpm") or str(_LOCAL_SWTPM))
SWTPM_LIBS = ":".join(
    str(p)
    for p in (
        TOOLS / "usr/lib/x86_64-linux-gnu",
        TOOLS / "usr/lib/x86_64-linux-gnu/swtpm",
    )
    if p.is_dir()
)


def log(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def find_qmp(sock_path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(sock_path))
    s.settimeout(5)
    f = s.makefile("rwb")

    def recv():
        line = f.readline()
        if not line:
            return None
        return json.loads(line)

    recv()  # greeting
    f.write(json.dumps({"execute": "qmp_capabilities"}).encode() + b"\n")
    f.flush()
    recv()
    return s, f


def qmp_cmd(f, cmd, args=None):
    msg = {"execute": cmd}
    if args:
        msg["arguments"] = args
    f.write(json.dumps(msg).encode() + b"\n")
    f.flush()


def has_install_complete_var(vars_path):
    try:
        data = Path(vars_path).read_bytes()
    except OSError:
        return False
    return "IncusOSInstallComplete".encode("utf-16-le") in data


def read_esp_file(image, filename):
    g = gpt.GPT(image, 512)
    part = None
    for p in g.partitions:
        if p.name == "esp":
            part = p
            break
    if part is None:
        # Fallback: EFI System Partition type GUID
        for p in g.partitions:
            if (
                gpt._guid_str(p.type_guid).lower()
                == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
            ):
                part = p
                break
    if part is None:
        raise RuntimeError("no ESP partition found in installed disk")
    offset, size = g.partition_bytes(part)
    tmp = Path(image).with_suffix(".esp.tmp")
    with open(image, "rb") as src, open(tmp, "wb") as dst:
        src.seek(offset)
        remaining = size
        while remaining:
            chunk = src.read(min(16 * 1024 * 1024, remaining))
            if not chunk:
                break
            dst.write(chunk)
            remaining -= len(chunk)
    try:
        out = subprocess.run(
            ["mcopy", "-i", str(tmp), f"::/{filename}", "-"],
            capture_output=True,
            check=False,
        )
        if out.returncode != 0:
            return None
        return out.stdout.decode(errors="replace")
    finally:
        tmp.unlink(missing_ok=True)


def start_swtpm(workdir):
    if not SWTPM.exists():
        raise SystemExit(
            f"swtpm not found at {SWTPM}; install the swtpm package or add swtpm to ~/.local/tools"
        )
    state = workdir / "tpm-state"
    state.mkdir(exist_ok=True)
    sock = workdir / "swtpm.sock"
    pid = workdir / "swtpm.pid"
    logf = workdir / "swtpm.log"
    env = dict(os.environ)
    if SWTPM_LIBS:
        env["LD_LIBRARY_PATH"] = SWTPM_LIBS
    subprocess.run(
        [
            str(SWTPM),
            "socket",
            "--tpm2",
            "--tpmstate",
            f"dir={state}",
            "--ctrl",
            f"type=unixio,path={sock}",
            "--pid",
            f"file={pid}",
            "--log",
            f"file={logf}",
            "--daemon",
        ],
        env=env,
        check=True,
    )
    for _ in range(50):
        if sock.exists():
            break
        time.sleep(0.1)
    if not sock.exists():
        raise RuntimeError("swtpm socket did not appear")
    return sock, pid


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--image",
        required=True,
        help="base install image (raw .img or .iso) — test build",
    )
    ap.add_argument(
        "--seed", required=True, help="test seed tar (mode test-wired or test-wifi)"
    )
    ap.add_argument("--mode", choices=["wired", "wifi"], required=True)
    ap.add_argument("--workdir", default=None)
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--target-size", default="60G")
    ap.add_argument("--mem", default="4096")
    ap.add_argument("--smp", default="4")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument(
        "--secureboot",
        action="store_true",
        help="use OVMF secure-boot firmware (requires matching seed)",
    )
    args = ap.parse_args()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    workdir = Path(
        args.workdir or (ROOT / "out" / "test-e2e" / f"{args.mode}-{stamp}")
    ).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    log(f"workdir: {workdir}")

    src = Path(args.image).resolve()
    install_media = workdir / (
        "install-media.iso" if src.suffix == ".iso" else "install-media.img"
    )
    shutil.copy2(src, install_media)
    sector = 2048 if install_media.suffix == ".iso" else 512
    inject_seed.inject(install_media, Path(args.seed), sector)
    log(f"prepared install media {install_media.name} with seed {Path(args.seed).name}")

    target = workdir / "target.img"
    subprocess.run(
        ["qemu-img", "create", "-f", "raw", str(target), args.target_size],
        check=True,
        capture_output=True,
    )

    vars_file = workdir / "ovmf_vars.fd"
    shutil.copy2(OVMF_VARS, vars_file)
    # Use the Secure Boot-capable OVMF code even for the degraded
    # (missing_secure_boot) test seed: the non-secboot OVMF build does not expose
    # the SecureBoot EFI variable at all, which IncusOS requires. With fresh blank
    # vars OVMF runs in Setup Mode (SecureBoot=0), which matches the test seed.
    code = OVMF_CODE_SECBOOT

    swtpm_sock, swtpm_pid = start_swtpm(workdir)
    log("swtpm started")

    qmp_sock = workdir / "qmp.sock"
    serial_log = workdir / "serial.log"
    qemu_log = workdir / "qemu.log"
    nic_mac = "52:54:00:aa:bb:cc" if args.mode == "wifi" else "52:54:00:12:34:56"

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
        f"if=pflash,format=raw,readonly=on,file={code}",
        "-drive",
        f"if=pflash,format=raw,file={vars_file}",
        "-chardev",
        f"socket,id=chrtpm,path={swtpm_sock}",
        "-tpmdev",
        "emulator,id=tpm0,chardev=chrtpm",
        "-device",
        "tpm-crb,tpmdev=tpm0",
        # Target NVMe disk
        "-drive",
        f"if=none,id=targetdrv,format=raw,file={target},cache=writeback,discard=unmap",
        "-device",
        "nvme,drive=targetdrv,serial=ATLAS-NVME-1,id=nvme0,bootindex=2",
        # Install media as USB storage so it can be detached after install.
        "-drive",
        f"if=none,id=usbdrv,format=raw,file={install_media},cache=writeback",
        "-device",
        "qemu-xhci,id=xhci",
        "-device",
        "usb-storage,bus=xhci.0,drive=usbdrv,id=usbstick,bootindex=1",
        # QEMU user-mode network NIC: wired test uses it directly; Wi-Fi test moves it to AP netns.
        "-netdev",
        "user,id=net0",
        "-device",
        f"virtio-net-pci,netdev=net0,mac={nic_mac}",
    ]

    qemu_out = open(qemu_log, "wb")  # noqa: SIM115 - kept open for the QEMU process lifetime
    log("starting QEMU")
    proc = subprocess.Popen(cmd, stdout=qemu_out, stderr=subprocess.STDOUT)

    qmp_f = None
    usb_detached = False
    start = time.time()
    install_seen_at = None
    try:
        while proc.poll() is None:
            elapsed = time.time() - start
            if elapsed > args.timeout:
                log(f"TIMEOUT after {args.timeout}s — killing QEMU")
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            if qmp_f is None and qmp_sock.exists():
                try:
                    _, qmp_f = find_qmp(qmp_sock)
                except OSError:
                    qmp_f = None
            if not usb_detached and has_install_complete_var(vars_file):
                install_seen_at = elapsed
                log(
                    f"IncusOSInstallComplete variable detected at {elapsed:.1f}s; detaching USB install media"
                )
                if qmp_f is not None:
                    qmp_cmd(qmp_f, "device_del", {"id": "usbstick"})
                usb_detached = True
            time.sleep(0.5)
    finally:
        rc = proc.returncode
        qemu_out.close()
        try:
            os.kill(int(swtpm_pid.read_text().strip()), 15)
        except (OSError, ValueError):
            pass
        log(f"QEMU exited rc={rc} after {time.time() - start:.1f}s")

    # Save a marker of what happened.
    summary = {
        "mode": args.mode,
        "image": str(src),
        "seed": str(Path(args.seed).resolve()),
        "qemu_rc": rc,
        "install_complete_var_seen": install_seen_at is not None,
        "usb_detached": usb_detached,
        "duration_s": round(time.time() - start, 1),
    }

    results_text = None
    try:
        results_text = read_esp_file(target, "incusos-test-results.txt")
    except Exception as exc:  # noqa: BLE001 - diagnostic path only
        log(f"reading ESP results failed: {exc}")

    if results_text:
        (workdir / "results.txt").write_text(results_text)
        log("results from ESP:\n" + results_text)
    else:
        log("no results file found on the installed ESP")

    # Parse results.
    results = []
    boots = 0
    done = False
    if results_text:
        for line in results_text.splitlines():
            if line.startswith("RESULT "):
                parts = line.split(" ", 3)
                results.append((parts[1], parts[2], parts[3] if len(parts) > 3 else ""))
            elif line.startswith("BOOT "):
                boots += 1
            elif line.startswith("DONE "):
                done = True
    failed = [r for r in results if r[1] != "PASS"]
    summary.update(
        {
            "boots": boots,
            "probe_done": done,
            "checks_total": len(results),
            "checks_failed": len(failed),
        }
    )
    (workdir / "summary.json").write_text(json.dumps(summary, indent=2))
    log(f"summary: {summary}")

    if failed:
        log("FAILED checks:")
        for name, status, detail in failed:
            log(f"  {name}: {status} {detail}")

    required = [
        "api_network_state",
        "default_route",
        "host_dns",
        "host_outbound_http",
        "fw_mgmt_tailnet_only",
    ]
    if args.mode == "wifi":
        required += [
            "wifi_associated",
            "wifi_ssid",
            "wifi_ipv4",
            "wifi_default_route",
            "fw_wifi_input_rules",
            "secret_not_in_logs",
            "seed_wifi_scrubbed",
            "iwd_profile_perms",
            "lan_icmp",
            "lan_mgmt_blocked",
            "wifi_outage_recovery",
            "wifi_state_after_recovery",
        ]
    required += [
        "incus_incusbr0",
        "incus_container_running",
        "guest_ipv4",
        "guest_gateway",
        "guest_nat_outbound",
        "guest_dns",
        "guest_outbound_http",
    ]
    seen = {r[0] for r in results if r[1] == "PASS"}
    missing = [r for r in required if r not in seen]

    ok = bool(results_text) and done and boots >= 2 and not failed and not missing
    if missing:
        log(f"MISSING required PASS checks: {missing}")
    log("E2E RESULT: " + ("PASS" if ok else "FAIL"))
    if not args.keep and ok:
        pass  # keep workdir for evidence by default; artifacts are useful
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
