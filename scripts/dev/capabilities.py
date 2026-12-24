"""Capability probing for the local client, container runtime, builder host and VM."""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from common import (
    detect_package_manager,
    install_command,
    kvm_access_fix,
    nested_fix_command,
    packages_for,
    run,
    toolchain_hash,
)
from host import Host, HostError


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    optional: bool = False


@dataclass
class ProbeReport:
    title: str
    checks: list[Check] = field(default_factory=list)
    facts: dict[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and not c.optional]

    @property
    def ok(self) -> bool:
        return not self.failed


HOST_PROBE_SCRIPT = r"""
printf 'uname_s=%s\n' "$(uname -s 2>/dev/null || true)"
printf 'arch=%s\n' "$(uname -m 2>/dev/null || true)"
printf 'cpus=%s\n' "$(getconf _NPROCESSORS_ONLN 2>/dev/null || nproc 2>/dev/null || echo 0)"
printf 'mem_kb=%s\n' "$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)"
printf 'disk_avail_kb=%s\n' "$(df -Pk "$HOME" 2>/dev/null | awk 'NR==2 {print $4}' || echo 0)"
printf 'home=%s\n' "$HOME"
for b in bash ssh sshd tar sha512sum sha256sum curl wget ss qemu-system-x86_64 qemu-img apt-get pacman dnf zypper python3; do
  if command -v "$b" >/dev/null 2>&1; then printf '%s=yes\n' "$b"; else printf '%s=no\n' "$b"; fi
done
if [ -e /dev/kvm ]; then printf 'kvm_exists=yes\n'; else printf 'kvm_exists=no\n'; fi
if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then printf 'kvm_rw=yes\n'; else printf 'kvm_rw=no\n'; fi
if id -nG 2>/dev/null | tr ' ' '\n' | grep -qx kvm; then printf 'kvm_group=yes\n'; else printf 'kvm_group=no\n'; fi
flags="$(grep -m1 -oE 'vmx|svm' /proc/cpuinfo 2>/dev/null || true)"
printf 'cpu_virt=%s\n' "${flags:-none}"
nested=""
for f in /sys/module/kvm_intel/parameters/nested /sys/module/kvm_amd/parameters/nested; do
  if [ -r "$f" ]; then nested="$(cat "$f" 2>/dev/null || true)"; break; fi
done
printf 'nested=%s\n' "${nested:-missing}"
printf 'qemu_version=%s\n' "$(qemu-system-x86_64 --version 2>/dev/null | head -n1 || true)"
"""


def parse_kv(text: str) -> dict[str, str]:
    facts: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            facts[key.strip()] = value.strip()
    return facts


def _truth(value: str | None) -> bool:
    return (value or "").lower() in ("yes", "true", "1", "y")


def probe_local_client() -> ProbeReport:
    report = ProbeReport("Client (this machine)")
    pm = detect_package_manager()
    pkgs = packages_for(pm)

    python_ok = shutil.which("python3") is not None
    report.checks.append(
        Check(
            "python3",
            python_ok,
            "present" if python_ok else "missing (required for repo client scripts)",
            "" if python_ok else install_command(pm, pkgs["client"]),
        )
    )
    ssh_ok = shutil.which("ssh") is not None
    keygen_ok = shutil.which("ssh-keygen") is not None
    report.checks.append(
        Check(
            "ssh client + ssh-keygen",
            ssh_ok and keygen_ok,
            "present" if ssh_ok and keygen_ok else "missing",
            "" if ssh_ok and keygen_ok else install_command(pm, pkgs["client"]),
        )
    )
    tar_ok = shutil.which("tar") is not None
    report.checks.append(
        Check(
            "tar",
            tar_ok,
            "present"
            if tar_ok
            else "missing (needed to sync the repo to environments)",
            "" if tar_ok else install_command(pm, ["tar"]),
        )
    )

    mise_ok = bool(
        os.environ.get("MISE_SHELL")
        or os.environ.get("MISE_EXE")
        or (Path.home() / ".local" / "bin" / "mise").exists()
        or (Path(__file__).resolve().parents[2] / "bin" / "mise").exists()
    )
    report.checks.append(
        Check(
            "mise wrapper",
            mise_ok,
            "present" if mise_ok else "not detected (run through ./bin/mise)",
            ""
            if mise_ok
            else "run ./bin/mise from the repository root (self-bootstraps mise)",
            optional=True,
        )
    )

    podman_bin = shutil.which("podman")
    podman_ok = False
    podman_detail = "not installed"
    if podman_bin:
        proc = run(
            ["podman", "info", "--format", "{{.Host.Security.Rootless}}"], timeout=20
        )
        out = (proc.stdout or b"").decode(errors="replace").strip()
        if proc.returncode == 0 and out.lower() == "true":
            podman_ok = True
            podman_detail = f"rootless usable ({podman_bin})"
        elif proc.returncode == 0:
            podman_detail = f"installed but not rootless (reported: {out!r})"
        else:
            err = (proc.stderr or b"").decode(errors="replace").strip().splitlines()
            podman_detail = "installed but not usable" + (f": {err[-1]}" if err else "")
    podman_fix = ""
    if not podman_ok:
        podman_fix = (
            f"{install_command(pm, pkgs['podman'])}; verify with `podman info` "
            "(rootless needs /etc/subuid and /etc/subgid entries; see your distro's podman rootless docs)"
        )
    report.checks.append(
        Check(
            "rootless Podman (light tier)",
            podman_ok,
            podman_detail,
            "" if podman_ok else podman_fix,
        )
    )

    report.facts["package_manager"] = pm or "unknown"
    report.facts["package_install"] = install_command(pm, pkgs["client"])
    return report


def probe_builder_host(
    target: str,
    *,
    cpus: int = 8,
    memory_gb: int = 24,
    disk_gb: int = 200,
) -> ProbeReport:
    report = ProbeReport(f"Builder host ({target})")
    host = Host(target)
    try:
        out = host.run_capture(HOST_PROBE_SCRIPT, timeout=30)
    except HostError as exc:
        report.checks.append(
            Check(
                "SSH reachability",
                False,
                str(exc),
                f"verify rootless SSH to {target}: `ssh {target} true` "
                "(configure ~/.ssh/config or authorized_keys)",
            )
        )
        return report
    # Any non-zero exit is handled above; parse facts.
    facts = parse_kv(out)
    report.facts = facts
    report.checks.append(Check("SSH reachability", True, f"connected to {target}"))

    pm = (
        "apt"
        if _truth(facts.get("apt-get"))
        else (
            "pacman"
            if _truth(facts.get("pacman"))
            else (
                "dnf"
                if _truth(facts.get("dnf"))
                else ("zypper" if _truth(facts.get("zypper")) else None)
            )
        )
    )
    report.facts["package_manager"] = pm or "unknown"
    pkgs = packages_for(pm)

    linux_ok = facts.get("uname_s") == "Linux"
    report.checks.append(Check("Linux host", linux_ok, facts.get("uname_s", "unknown")))
    arch_ok = facts.get("arch") == "x86_64"
    report.checks.append(
        Check(
            "x86_64 architecture",
            arch_ok,
            facts.get("arch", "unknown"),
            ""
            if arch_ok
            else "v1 ephemeral builder uses the Debian 13 amd64 cloud image; use an amd64 host",
        )
    )

    qemu_ok = _truth(facts.get("qemu-system-x86_64"))
    report.checks.append(
        Check(
            "qemu-system-x86_64",
            qemu_ok,
            facts.get("qemu_version") or ("present" if qemu_ok else "missing"),
            "" if qemu_ok else install_command(pm, pkgs["qemu"]),
        )
    )
    qemu_img_ok = _truth(facts.get("qemu-img"))
    report.checks.append(
        Check(
            "qemu-img",
            qemu_img_ok,
            "present" if qemu_img_ok else "missing",
            "" if qemu_img_ok else install_command(pm, pkgs["qemu"]),
        )
    )

    kvm_exists = _truth(facts.get("kvm_exists"))
    kvm_rw = _truth(facts.get("kvm_rw"))
    kvm_group = _truth(facts.get("kvm_group"))
    kvm_detail = (
        "read/write"
        if kvm_rw
        else ("present but not accessible by this user" if kvm_exists else "missing")
    )
    if kvm_exists and not kvm_rw and kvm_group:
        kvm_detail += " (kvm group is set on this login; check ACLs)"
    report.checks.append(
        Check(
            "/dev/kvm access",
            kvm_rw,
            kvm_detail,
            "" if kvm_rw else kvm_access_fix(pm),
        )
    )

    cpu_virt = facts.get("cpu_virt", "none")
    virt_ok = cpu_virt in ("vmx", "svm")
    report.checks.append(
        Check(
            "CPU virtualization flag (vmx/svm)",
            virt_ok,
            cpu_virt,
            "" if virt_ok else "enable Intel VT-x / AMD-V in firmware and reboot",
        )
    )

    nested = facts.get("nested", "missing")
    nested_ok = nested.lower() in ("y", "1", "yes", "true")
    report.checks.append(
        Check(
            "nested virtualization",
            nested_ok,
            f"nested={nested}",
            "" if nested_ok else nested_fix_command(cpu_virt),
        )
    )

    try:
        host_cpus = int(float(facts.get("cpus", "0") or 0))
    except ValueError:
        host_cpus = 0
    try:
        mem_kb = int(float(facts.get("mem_kb", "0") or 0))
    except ValueError:
        mem_kb = 0
    try:
        disk_kb = int(float(facts.get("disk_avail_kb", "0") or 0))
    except ValueError:
        disk_kb = 0
    mem_gib = mem_kb / 1024 / 1024
    disk_gib = disk_kb / 1024 / 1024

    cpu_ok = host_cpus >= cpus
    report.checks.append(
        Check(
            f"CPU count >= {cpus}",
            cpu_ok,
            f"{host_cpus} online",
            "" if cpu_ok else f"use --cpus {max(host_cpus, 1)} or a larger host",
        )
    )
    mem_ok = mem_gib >= memory_gb
    report.checks.append(
        Check(
            f"memory >= {memory_gb} GiB",
            mem_ok,
            f"{mem_gib:.1f} GiB available",
            ""
            if mem_ok
            else f"use --memory-gb {max(int(mem_gib), 1)} or a larger host",
        )
    )
    disk_ok = disk_gib >= disk_gb
    report.checks.append(
        Check(
            f"free disk >= {disk_gb} GiB for the VM disk",
            disk_ok,
            f"{disk_gib:.1f} GiB free under $HOME",
            ""
            if disk_ok
            else f"use --disk-gb {max(int(disk_gib) - 1, 1)} or free space / use another host",
        )
    )

    fetch_ok = _truth(facts.get("curl")) or _truth(facts.get("wget"))
    report.checks.append(
        Check(
            "curl or wget (cloud image download)",
            fetch_ok,
            "curl"
            if _truth(facts.get("curl"))
            else ("wget" if _truth(facts.get("wget")) else "missing"),
            "" if fetch_ok else install_command(pm, ["curl"]),
        )
    )
    for tool_name in ("tar", "sha512sum", "bash"):
        ok = _truth(facts.get(tool_name))
        report.checks.append(
            Check(
                tool_name,
                ok,
                "present" if ok else "missing",
                ""
                if ok
                else install_command(pm, [tool_name if pm != "apt" else "coreutils"]),
            )
        )
    report.checks.append(
        Check(
            "ss (port selection; optional)",
            _truth(facts.get("ss")),
            "present"
            if _truth(facts.get("ss"))
            else "missing (falls back to port 2222)",
            optional=True,
        )
    )
    return report


def probe_builder_vm(state: dict | None) -> ProbeReport:
    report = ProbeReport("Builder VM")
    if not state:
        report.checks.append(
            Check(
                "builder state",
                False,
                "no builder registered on this client",
                "run `bin/mise run builder:create --host <user@kvm-host>` (or `--host local`)",
            )
        )
        return report
    # Imported lazily to avoid a cycle (builder imports capabilities helpers).
    from builder import guest_ssh_argv, load_state

    state = load_state() or state
    host_target = state.get("host", "local")
    host = Host(host_target)
    port = state.get("guest_port")
    key_path = state.get("key_path")
    report.facts["host"] = host_target
    report.facts["port"] = str(port)
    report.facts["state_file"] = (
        str(Path(key_path).parent / "state.json") if key_path else ""
    )
    try:
        pid_text = host.run_capture(
            'pidfile="$HOME/.local/state/homelab/builder-vm/vm.pid"\n'
            'if [ -f "$pidfile" ]; then cat "$pidfile"; fi\n',
            timeout=20,
        ).strip()
    except HostError as exc:
        report.checks.append(
            Check(
                "host reachable", False, str(exc), "check the builder host SSH target"
            )
        )
        pid_text = ""
    pid_alive = False
    if pid_text:
        try:
            host.run_capture(
                f"kill -0 {int(pid_text)} 2>/dev/null && echo alive", timeout=10
            )
            pid_alive = True
        except (ValueError, HostError):
            pid_alive = False
    report.checks.append(
        Check(
            "VM process running",
            pid_alive,
            f"pid {pid_text}" if pid_alive else "not running",
            ""
            if pid_alive
            else "recreate with `bin/mise run builder:destroy --force` then `builder:create`",
        )
    )
    ssh_ok = False
    ssh_detail = "unreachable"
    if pid_alive:
        argv = guest_ssh_argv(state, ["true"])
        proc = run(argv, timeout=25)
        ssh_ok = proc.returncode == 0
        ssh_detail = "reachable" if ssh_ok else "SSH failed"
    report.checks.append(
        Check(
            "guest SSH",
            ssh_ok,
            ssh_detail,
            ""
            if ssh_ok
            else "check `bin/mise run builder:status`; rebuild the builder if boot failed",
        )
    )
    ready = bool(state.get("ready"))
    report.checks.append(
        Check(
            "toolchain provisioned",
            ready,
            "ready" if ready else "not provisioned",
            ""
            if ready
            else "builder:create did not finish provisioning; inspect via `builder:ssh`",
        )
    )
    if ssh_ok:
        try:
            marker = guest_run(
                state,
                "cat /opt/homelab/toolchain-profile 2>/dev/null || true",
            )
            report.facts["toolchain_profile"] = marker.strip().replace("\n", " ")
            current_hash = toolchain_hash()
            marker_hash = ""
            for line in marker.splitlines():
                if line.startswith("hash="):
                    marker_hash = line.split("=", 1)[1].strip()
            if marker_hash and marker_hash != current_hash:
                report.checks.append(
                    Check(
                        "toolchain matches repo definition",
                        False,
                        "builder toolchain differs from env/toolchain",
                        "rebuild the builder (`builder:destroy` + `builder:create`) to pick up new pins",
                    )
                )
            else:
                report.checks.append(
                    Check(
                        "toolchain matches repo definition",
                        True,
                        f"hash {marker_hash[:12] or 'unknown'}",
                    )
                )
        except HostError:
            pass
    return report


def guest_run(state: dict, command: str) -> str:
    from builder import guest_ssh_argv

    proc = run(guest_ssh_argv(state, ["bash", "-lc", command]), timeout=60)
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode(errors="replace").strip()
        raise HostError(f"guest command failed (rc={proc.returncode}): {err}")
    return (proc.stdout or b"").decode(errors="replace")


def host_ready(target: str, *, cpus: int, memory_gb: int, disk_gb: int) -> ProbeReport:
    return probe_builder_host(target, cpus=cpus, memory_gb=memory_gb, disk_gb=disk_gb)


def print_report(report: ProbeReport) -> None:
    print(f"== {report.title}")
    for check in report.checks:
        mark = "OK  " if check.ok else ("WARN" if check.optional else "FAIL")
        print(f"  [{mark}] {check.name}: {check.detail}")
        if not check.ok and check.fix:
            print(f"         fix: {check.fix}")
    for key in ("package_manager", "package_install"):
        if report.facts.get(key):
            print(f"  info: {key}={report.facts[key]}")
    sys.stdout.flush()


def reports_to_data(reports: list[ProbeReport]) -> list[dict]:
    return [
        {
            "title": r.title,
            "ok": r.ok,
            "checks": [
                {
                    "name": c.name,
                    "ok": c.ok,
                    "detail": c.detail,
                    "fix": c.fix,
                    "optional": c.optional,
                }
                for c in r.checks
            ],
            "facts": r.facts,
        }
        for r in reports
    ]


def print_json(reports: list[ProbeReport]) -> None:
    print(json.dumps(reports_to_data(reports), indent=2))


def podman_usable() -> bool:
    if shutil.which("podman") is None:
        return False
    proc = run(
        ["podman", "info", "--format", "{{.Host.Security.Rootless}}"], timeout=20
    )
    return (
        proc.returncode == 0 and (proc.stdout or b"").decode().strip().lower() == "true"
    )
