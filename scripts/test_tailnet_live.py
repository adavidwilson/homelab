#!/usr/bin/env python3
"""Live real-tailnet modality test on an installed full-deployment target.

Takes the powered-off target of a full `test_bootstrap_e2e.py --full --real-acme`
run and verifies every Hermes modality over the real Tailscale tailnet through
the private lab DNS names:

  * HTTPS webapp https://hermes.<lab_domain> (staging cert verified): login
    page, basic password sign-in, /api/auth/me, /api/status
  * SSH root@hermes-ssh.<lab_domain> and hermes@hermes-ssh.<lab_domain>
  * VNC hermes-vnc.<lab_domain>:5900 (RFB banner + VncAuth)
  * DNS names for caddy/test/hermes/hermes-ssh/hermes-vnc

Already-bootstrapped targets have `ServicesSeedApplied=true`, so IncusOS
ignores a `services.yaml` placed in the seed after the first boot.  The test
therefore uses two boots:

  1. API-mode boot: patch probe.yaml for the simulated `_tailscale0` veth and
     boot with the QEMU hostfwd port; install a one-shot helper unit inside the
     mgmt guest (which may reach the host IncusOS API on `10.10.0.1:8443`).
  2. Real-tailnet boot: patch probe.yaml for `real_tailnet_test`; the helper
     PUTs `/os/1.0/services/tailscale` with the reusable operator auth key and
     the host joins the real tailnet cleanly (no simulated veth conflict).
     The Tailscale client is started immediately so a peer is online when the
     in-guest probe runs `tailscale ping`; the probe then confirms the host
     joined, advertises 10.10.0.0/24 and scrubbed the seed.

Asserts both the real-tailnet probe checks from the ESP and the client's
modality results, copies evidence and quits QEMU.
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
from test_bootstrap_e2e import operator_path, write_operator_incus_conf
from test_e2e import OVMF_CODE_SECBOOT, find_qmp, log, qmp_cmd, start_swtpm

REQUIRED_PROBE_CHECKS = {
    "api_network_state",
    "wifi_associated",
    "fw_mgmt_tailnet_only",
    "real_tailnet_backend",
    "real_tailnet_self_ip",
    "real_tailnet_peers",
    "real_tailnet_ping",
    "real_tailnet_route_advertised",
    "seed_services_authkey_scrubbed",
}

MGMT_ENSURE_SH = r"""#!/bin/bash
# TEST-ONLY: idempotently ensure the host Tailscale service is enabled with the
# operator auth key and reaches Running. Installed into the mgmt guest while
# the builder has host API access; runs once on the next (real-tailnet) boot
# and disables itself after success.
set -uo pipefail
LOG=/var/log/atlas-tailscale-ensure.log
KEYFILE=/root/.config/atlas-tailscale-authkey
CERT=/root/.config/incus/client.crt
CKEY=/root/.config/incus/client.key
CA=/root/.config/incus/servercerts/atlas.crt
URL=https://atlas:8443/os/1.0/services/tailscale
log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >> "$LOG"; }

cleanup_done() {
  if [ -f "$KEYFILE" ]; then
    shred -u "$KEYFILE" 2>/dev/null || rm -f "$KEYFILE"
    log "removed auth key file"
  fi
  systemctl disable atlas-tailscale-ensure.service >/dev/null 2>&1 || true
  log "disabled ensure unit"
}

command -v jq >/dev/null 2>&1 || { log "jq missing"; exit 1; }

body=""
for i in $(seq 1 40); do
  body=$(curl -sS --max-time 10 --resolve atlas:8443:10.10.0.1 --cert "$CERT" --key "$CKEY" --cacert "$CA" "$URL" 2>/dev/null) || body=""
  [ -n "$body" ] && break
  sleep 3
done
if [ -z "$body" ]; then log "host IncusOS API unreachable"; exit 1; fi
enabled=$(printf '%s' "$body" | jq -r '.metadata.config.enabled // false')
state=$(printf '%s' "$body" | jq -r '.metadata.state.backend_state // empty')
log "initial enabled=$enabled state=$state"
if [ "$enabled" = "true" ] && [ "$state" = "Running" ]; then
  log "already running"
  cleanup_done
  exit 0
fi

if [ ! -f "$KEYFILE" ]; then log "no auth key file"; exit 1; fi
key=$(tr -d '\r\n' < "$KEYFILE")
payload=$(jq -n --arg k "$key" '{config:{enabled:true,auth_key:$k,port:41641,advertised_routes:["10.10.0.0/24"],accept_routes:false,accept_dns:false}}')
[ -n "$payload" ] || { log "payload build failed"; exit 1; }
log "sending PUT config"
resp=$(printf '%s' "$payload" | curl -sS --max-time 150 --resolve atlas:8443:10.10.0.1 --cert "$CERT" --key "$CKEY" --cacert "$CA" -H 'Content-Type: application/json' -X PUT --data-binary @- -w '\nHTTP_CODE=%{http_code}' "$URL" 2>&1)
code=$(printf '%s' "$resp" | tail -n1)
log "PUT result $code"
unset key payload

for i in $(seq 1 30); do
  sleep 4
  body=$(curl -sS --max-time 10 --resolve atlas:8443:10.10.0.1 --cert "$CERT" --key "$CKEY" --cacert "$CA" "$URL" 2>/dev/null) || body=""
  state=$(printf '%s' "$body" | jq -r '.metadata.state.backend_state // empty' 2>/dev/null)
  ips=$(printf '%s' "$body" | jq -r '[.metadata.state.self.tailscale_ips[]?] | join(",")' 2>/dev/null)
  health=$(printf '%s' "$body" | jq -r '[.metadata.state.health[]?] | join("; ")' 2>/dev/null)
  log "poll state=$state ips=${ips:-none} health=${health:-}"
  if [ "$state" = "Running" ]; then
    log "tailscale Running"
    cleanup_done
    exit 0
  fi
done
log "tailscale did not reach Running"
exit 1
"""

MGMT_ENSURE_UNIT = """[Unit]
Description=Ensure atlas host Tailscale service is configured (test bootstrap)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/atlas-tailscale-ensure.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""


def esp_geometry(target: Path) -> tuple[int, int]:
    g = gpt.GPT(target, 512)
    part = g.find("esp")
    return g.partition_bytes(part)


def fresh_esp_results(target: Path, offset: int, size: int) -> str:
    """Read the ESP with direct I/O (mcopy via page cache can return stale data)."""
    esp = target.parent / ".tailnet-esp-live.img"
    try:
        subprocess.run(
            [
                "dd",
                f"if={target}",
                f"of={esp}",
                "iflag=direct",
                "bs=1M",
                f"skip={offset // (1024 * 1024)}",
                f"count={size // (1024 * 1024)}",
                "status=none",
            ],
            check=True,
        )
        out = subprocess.run(
            ["mcopy", "-i", str(esp), "::/incusos-test-results.txt", "-"],
            capture_output=True,
            check=False,
        )
    finally:
        esp.unlink(missing_ok=True)
    if out.returncode != 0:
        return ""
    return out.stdout.decode(errors="replace")


def last_boot_section(text: str) -> str:
    lines = text.splitlines()
    idx = 0
    for i, line in enumerate(lines):
        if line.startswith("BOOT ") and not line.startswith("BOOT_DONE"):
            idx = i
    return "\n".join(lines[idx:])


def section_boot_id(section: str) -> str:
    if section.startswith("BOOT "):
        parts = section.split(None, 2)
        if len(parts) >= 2:
            return parts[1]
    return ""


def parse_results(section: str) -> dict[str, tuple[str, str]]:
    results = {}
    for line in section.splitlines():
        parts = line.split(" ", 3)
        if len(parts) >= 3 and parts[0] == "RESULT":
            results[parts[1]] = (parts[2], parts[3] if len(parts) > 3 else "")
    return results


def patch_seed(target: Path, probe_mode: str) -> None:
    patch = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/prepare_tailnet_target.py"),
            "--target",
            str(target),
            "--probe-mode",
            probe_mode,
            "--drop-services",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if patch.returncode != 0:
        raise SystemExit(f"prepare_tailnet_target failed: {patch.stderr}")
    log(patch.stdout.strip())


def qemu_cmdline(
    args,
    target: Path,
    vars_file: Path,
    swtpm_sock: str,
    qmp_sock,
    serial_log,
    hostfwd: bool,
):
    netdev = "user,id=net0"
    if hostfwd:
        netdev += ",hostfwd=tcp:127.0.0.1:8443-10.0.2.15:8443"
    return [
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
        "nvme,drive=targetdrv,serial=ATLAS-NVME-1,id=nvme0",
        "-netdev",
        netdev,
        "-device",
        "virtio-net-pci,netdev=net0,mac=52:54:00:aa:bb:cc",
    ]


def stop_qemu(proc, qemu_out, wd: Path, qmp_sock: Path, swtpm_pid: Path) -> None:
    try:
        if qmp_sock.exists():
            _, qmp_f = find_qmp(qmp_sock)
            qmp_cmd(qmp_f, "quit")
    except (OSError, ValueError):
        pass
    if proc is not None and proc.poll() is None:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    if qemu_out is not None:
        qemu_out.close()
    try:
        os.kill(int(swtpm_pid.read_text().strip()), 15)
    except (OSError, ValueError):
        pass
    time.sleep(1)


def start_qemu(args, wd: Path, target: Path, vars_file: Path, tag: str, hostfwd: bool):
    qmp_sock = wd / f"qmp-{tag}.sock"
    serial_log = wd / f"serial-{tag}.log"
    qemu_log = wd / f"qemu-{tag}.log"
    for stale in (wd / "swtpm.sock", wd / "swtpm.pid", qmp_sock, serial_log, qemu_log):
        stale.unlink(missing_ok=True)
    swtpm_sock, swtpm_pid = start_swtpm(wd)
    cmd = qemu_cmdline(
        args, target, vars_file, swtpm_sock, qmp_sock, serial_log, hostfwd
    )
    qemu_out = open(qemu_log, "wb")  # noqa: SIM115 - kept open for QEMU lifetime
    proc = subprocess.Popen(cmd, stdout=qemu_out, stderr=subprocess.STDOUT)
    return proc, qemu_out, qmp_sock, serial_log, swtpm_pid


def incus_run(conf: Path, *argv: str, timeout: int = 60, check: bool = True):
    env = os.environ.copy()
    env["INCUS_CONF"] = str(conf)
    env["PATH"] = operator_path()
    p = subprocess.run(
        ["incus", *argv],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and p.returncode != 0:
        raise RuntimeError(f"incus {' '.join(argv)} failed: {p.stderr.strip()}")
    return p


def wait_host_api(wd: Path, timeout: int = 420) -> Path:
    conf = wd / "tailnet-operator-conf"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", 8443), timeout=2):
                pass
            if not (conf / "config.yml").exists():
                write_operator_incus_conf(conf, "127.0.0.1", 8443)
            p = incus_run(conf, "info", timeout=15, check=False)
            if p.returncode == 0:
                return conf
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        time.sleep(5)
    raise RuntimeError("timeout waiting for host Incus API over hostfwd")


def wait_instance_running(conf: Path, name: str, timeout: int = 300) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        p = incus_run(conf, "list", "--format", "csv", timeout=20, check=False)
        for line in p.stdout.splitlines():
            parts = line.strip().split(",")
            if len(parts) >= 2 and parts[0] == name and parts[1] == "RUNNING":
                return
        time.sleep(5)
    raise RuntimeError(f"timeout waiting for instance {name} to be RUNNING")


def install_mgmt_helper(wd: Path, conf: Path, auth_key_file: Path) -> None:
    helper_dir = wd / "tailnet-mgmt-helper"
    helper_dir.mkdir(exist_ok=True)
    (helper_dir / "atlas-tailscale-ensure.sh").write_text(MGMT_ENSURE_SH)
    (helper_dir / "atlas-tailscale-ensure.service").write_text(MGMT_ENSURE_UNIT)
    key_tmp = helper_dir / "authkey.tmp"
    key_tmp.write_text(auth_key_file.read_text().strip() + "\n")
    os.chmod(key_tmp, 0o600)
    try:
        incus_run(
            conf,
            "file",
            "push",
            str(helper_dir / "atlas-tailscale-ensure.sh"),
            "mgmt/usr/local/sbin/atlas-tailscale-ensure.sh",
        )
        incus_run(
            conf,
            "file",
            "push",
            str(helper_dir / "atlas-tailscale-ensure.service"),
            "mgmt/etc/systemd/system/atlas-tailscale-ensure.service",
        )
        incus_run(
            conf,
            "file",
            "push",
            str(key_tmp),
            "mgmt/root/.config/atlas-tailscale-authkey",
        )
    finally:
        key_tmp.unlink(missing_ok=True)
    incus_run(
        conf,
        "exec",
        "mgmt",
        "--",
        "sh",
        "-c",
        "chown root:root /usr/local/sbin/atlas-tailscale-ensure.sh "
        "/root/.config/atlas-tailscale-authkey "
        "/etc/systemd/system/atlas-tailscale-ensure.service && "
        "chmod 755 /usr/local/sbin/atlas-tailscale-ensure.sh && "
        "chmod 600 /root/.config/atlas-tailscale-authkey && "
        "systemctl daemon-reload && systemctl enable atlas-tailscale-ensure.service",
    )
    log("installed host-Tailscale ensure helper in mgmt guest")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--workdir",
        required=True,
        help="Full bootstrap E2E workdir containing target.img/ovmf_vars.fd/tpm-state",
    )
    ap.add_argument("--timeout", type=int, default=2400)
    ap.add_argument("--mem", default="12288")
    ap.add_argument("--smp", default="6")
    ap.add_argument("--client-workdir", default=None)
    ap.add_argument(
        "--client-auth-key-file",
        default=str(ROOT / "secrets/tailscale-authkey"),
    )
    ap.add_argument("--ssh-key", default=str(ROOT / "out/bootstrap/hermes_ed25519"))
    ap.add_argument(
        "--skip-agent-install",
        action="store_true",
        help="skip the API-mode boot that installs the mgmt helper (host Tailscale already configured)",
    )
    args = ap.parse_args()

    wd = Path(args.workdir).resolve()
    target = wd / "target.img"
    vars_file = wd / "ovmf_vars.fd"
    for required in (target, vars_file):
        if not required.exists():
            raise SystemExit(f"missing {required}")
    if not args.skip_agent_install:
        patch_seed(target, "api")

    start = time.time()
    offset, size = esp_geometry(target)
    summary = {
        "workdir": str(wd),
        "target": str(target),
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "agent_installed": not args.skip_agent_install,
    }
    rc = 1
    serial_real = wd / "serial-real.log"
    proc = qemu_out = qmp_sock = swtpm_pid = None
    try:
        if not args.skip_agent_install:
            # Phase 1: API-mode boot to install the mgmt helper.
            log("phase 1: API-mode boot to install host-Tailscale helper in mgmt guest")
            proc, qemu_out, qmp_sock, _serial_api, swtpm_pid = start_qemu(
                args, wd, target, vars_file, "api", hostfwd=True
            )
            conf = wait_host_api(wd)
            wait_instance_running(conf, "mgmt")
            install_mgmt_helper(wd, conf, Path(args.client_auth_key_file))
            stop_qemu(proc, qemu_out, wd, qmp_sock, swtpm_pid)
            proc = qemu_out = qmp_sock = swtpm_pid = None
            patch_seed(target, "real")
        else:
            log("skipping API-mode helper install (--skip-agent-install)")
            patch_seed(target, "real")
        log("phase 2: starting QEMU real-tailnet boot and tailnet client")
        prev_section = last_boot_section(fresh_esp_results(target, offset, size))
        prev_boot_id = section_boot_id(prev_section)
        client_wd = args.client_workdir or str(
            ROOT / "out/test-e2e" / f"tailnet-client-{time.strftime('%Y%m%d-%H%M%S')}"
        )
        client_cmd = [
            sys.executable,
            str(ROOT / "scripts/test_tailnet_client.py"),
            "--modalities",
            "--auth-key-file",
            args.client_auth_key_file,
            "--ssh-key",
            args.ssh_key,
            "--workdir",
            client_wd,
        ]
        proc, qemu_out, qmp_sock, serial_real, swtpm_pid = start_qemu(
            args, wd, target, vars_file, "real", hostfwd=False
        )
        client_out = wd / "tailnet-client-stdout.log"
        with open(client_out, "wb") as cout:
            client = subprocess.Popen(client_cmd, stdout=cout, stderr=subprocess.STDOUT)
            client_rc = None
            deadline = start + args.timeout
            probe_ready = False
            probe_results: dict[str, tuple[str, str]] = {}
            probe_section = ""
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError("QEMU exited during the real-tailnet boot")
                if client.poll() is not None and client_rc is None:
                    client_rc = client.returncode
                    log(f"tailnet client exited rc={client_rc}")
                txt = fresh_esp_results(target, offset, size)
                section = last_boot_section(txt)
                boot_id = section_boot_id(section)
                if boot_id and boot_id != prev_boot_id and "BOOT_DONE" in section:
                    results = parse_results(section)
                    if "real_tailnet_route_advertised" in results:
                        probe_ready = True
                        probe_results = results
                        probe_section = section
                        break
                    probe_results = results
                elif boot_id == prev_boot_id:
                    probe_section = ""
                if probe_results and any(
                    v[0] == "FAIL" for v in probe_results.values()
                ):
                    log("probe reported failures; waiting for client to finish")
                time.sleep(10)
            if client_rc is None:
                try:
                    client_rc = client.wait(timeout=max(10, deadline - time.time()))
                except subprocess.TimeoutExpired:
                    client.kill()
                    raise RuntimeError("tailnet client timeout") from None
            summary["client_rc"] = client_rc
            summary["client_workdir"] = client_wd
            summary["client_stdout"] = str(client_out)
            if not probe_ready:
                raise RuntimeError("timeout waiting for real-tailnet probe completion")
            log(
                f"host joined the real tailnet; probe completed after {time.time() - start:.1f}s"
            )

        (wd / "tailnet-live-results.txt").write_text(probe_section + "\n")
        failed_probe = sorted(
            k
            for k in REQUIRED_PROBE_CHECKS
            if probe_results.get(k, ("MISSING", ""))[0] != "PASS"
        )
        summary["probe_results"] = len(probe_results)
        summary["probe_failed"] = {
            k: probe_results.get(k, ("MISSING", "")) for k in failed_probe
        }
        summary["client_summary"] = str(Path(client_wd) / "summary.json")
        if failed_probe:
            raise RuntimeError(f"real-tailnet probe checks failed: {failed_probe}")
        if client_rc != 0:
            raise RuntimeError("tailnet client modality test failed; see evidence")
        probe_all_failed = sorted(k for k, v in probe_results.items() if v[0] == "FAIL")
        summary["probe_all_failed"] = probe_all_failed
        if probe_all_failed:
            raise RuntimeError(f"probe reported FAIL checks: {probe_all_failed}")
        summary["duration_s"] = round(time.time() - start, 1)
        rc = 0
        log("real-tailnet live modalities test PASSED")
    except Exception as exc:  # noqa: BLE001 - record any test failure
        summary["error"] = str(exc)
        log(f"FAILURE: {exc}")
    finally:
        if proc is not None:
            stop_qemu(proc, qemu_out, wd, qmp_sock, swtpm_pid)
        summary["duration_s"] = summary.get("duration_s", round(time.time() - start, 1))
        (wd / "tailnet-live-summary.json").write_text(
            json.dumps(summary, indent=2) + "\n"
        )
        outdir = ROOT / "out/evidence"
        outdir.mkdir(exist_ok=True)
        shutil.copyfile(
            wd / "tailnet-live-summary.json",
            outdir / "real-tailnet-live-summary.json",
        )
        if serial_real.exists():
            shutil.copyfile(serial_real, outdir / "real-tailnet-live-serial.log")
        if (wd / "tailnet-live-results.txt").exists():
            shutil.copyfile(
                wd / "tailnet-live-results.txt",
                outdir / "real-tailnet-live-results.txt",
            )
        cwd_summary = summary.get("client_summary")
        if cwd_summary and Path(cwd_summary).exists():
            shutil.copyfile(cwd_summary, outdir / "real-tailnet-client-summary.json")
        if (wd / "tailnet-client-stdout.log").exists():
            shutil.copyfile(
                wd / "tailnet-client-stdout.log",
                outdir / "real-tailnet-client-output.txt",
            )
    return rc


if __name__ == "__main__":
    sys.exit(main())
