#!/usr/bin/env python3
"""Real tailnet join test in QEMU (uses the reusable operator Tailscale auth key).

Builds a test-tailnet seed (test Wi-Fi AP + real `services.yaml` Tailscale auth
key from `secrets/tailscale-authkey`), boots the test image, and lets the
in-guest test probe verify that tailscaled reaches BackendState=Running, gets a
Tailscale IP, sees peers, can tailscale-ping an online peer, advertises
10.10.0.0/24, and that the auth key is scrubbed from the installed seed.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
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

REQUIRED_CHECKS = {
    "api_network_state",
    "wifi_associated",
    "wifi_ssid",
    "fw_mgmt_tailnet_only",
    "fw_wifi_input_rules",
    "real_tailnet_backend",
    "real_tailnet_self_ip",
    "real_tailnet_peers",
    "real_tailnet_ping",
    "real_tailnet_route_advertised",
    "seed_services_authkey_scrubbed",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True)
    ap.add_argument("--workdir", default=None)
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--mem", default="6144")
    ap.add_argument("--smp", default="4")
    ap.add_argument("--target-size", default="70G")
    args = ap.parse_args()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    workdir = Path(
        args.workdir or (ROOT / "out/test-e2e" / f"tailnet-{stamp}")
    ).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    log(f"workdir: {workdir}")
    log(
        "NOTE: this test uses the reusable Tailscale auth key (delete the QEMU node when done)"
    )

    seed = workdir / "tailnet-test-seed.tar"
    p = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/make_seed.py"),
            "--mode",
            "test-tailnet",
            "--out",
            str(seed),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if p.returncode != 0:
        raise RuntimeError(f"failed to render test-tailnet seed: {p.stderr[-1000:]}")
    log(f"prepared real-tailnet test seed {seed.name}")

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
        "user,id=net0",
        "-device",
        "virtio-net-pci,netdev=net0,mac=52:54:00:aa:bb:cc",
    ]
    qemu_out = open(qemu_log, "wb")  # noqa: SIM115 - kept open for QEMU lifetime
    log("starting QEMU")
    proc = subprocess.Popen(cmd, stdout=qemu_out, stderr=subprocess.STDOUT)
    qmp_f = None
    usb_detached = False
    start = time.time()
    rc = 1
    summary = {"workdir": str(workdir), "image": str(src)}
    try:
        while proc.poll() is None:
            elapsed = time.time() - start
            if elapsed > args.timeout:
                raise RuntimeError(f"timeout after {elapsed:.1f}s")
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
            time.sleep(0.5)
        if not usb_detached:
            raise RuntimeError("QEMU exited before install completed")
        log(f"QEMU exited after {time.time() - start:.1f}s (probe poweroff)")
    except Exception as exc:  # noqa: BLE001 - record test failure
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
        try:
            results_text = read_esp_file(target, "incusos-test-results.txt")
        except Exception as exc:  # noqa: BLE001 - diagnostic path only
            results_text = None
            log(f"reading ESP results failed: {exc}")
        if results_text:
            (workdir / "results.txt").write_text(results_text)
            log("results from ESP:\n" + results_text)
        results = {}
        for line in (results_text or "").splitlines():
            if line.startswith("RESULT "):
                parts = line.split(" ", 3)
                if len(parts) >= 3:
                    results[parts[1]] = {
                        "status": parts[2],
                        "detail": parts[3] if len(parts) > 3 else "",
                    }
        failed = [k for k, v in results.items() if v["status"] != "PASS"]
        missing = sorted(REQUIRED_CHECKS - set(results))
        summary.update(
            {
                "checks_total": len(results),
                "checks_failed": failed,
                "checks_missing": missing,
                "tailnet": results.get("real_tailnet_self_ip"),
            }
        )
        if results_text and not failed and not missing:
            rc = 0
            log("real tailnet connection test PASSED")
        else:
            log(f"real tailnet test FAILED: failed={failed} missing={missing}")
        (workdir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        outdir = ROOT / "out/evidence"
        outdir.mkdir(exist_ok=True)
        shutil.copyfile(workdir / "summary.json", outdir / "real-tailnet-summary.json")
        if (workdir / "results.txt").exists():
            shutil.copyfile(
                workdir / "results.txt", outdir / "real-tailnet-results.txt"
            )
        if serial_log.exists():
            shutil.copyfile(serial_log, outdir / "real-tailnet-serial.log")
    return rc


if __name__ == "__main__":
    sys.exit(main())
