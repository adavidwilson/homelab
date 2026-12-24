"""Shared helpers for the host-side homelab developer tooling.

Only the Python standard library is used here: this code is the minimal client
runtime that spawns containers, SSH sessions and builder VMs. Repository
toolchains live inside env/toolchain and never run on the host OS.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mgmt" / "files"))
import opslib

TOOLCHAIN_DIR = ROOT / "env" / "toolchain"
CONTAINERFILE = ROOT / "env" / "dev" / "Containerfile"


NESTED_READ_SHELL = r"""nested=""
for f in /sys/module/kvm_intel/parameters/nested /sys/module/kvm_amd/parameters/nested; do
  if [ -r "$f" ]; then nested="$(cat "$f" 2>/dev/null || true)"; break; fi
done"""
NESTED_PROBE_SHELL = (
    NESTED_READ_SHELL + "\nprintf 'nested=%s\\n' \"${nested:-missing}\""
)


def state_base_dir() -> Path:
    override = os.environ.get("HOMELAB_STATE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg).expanduser() / "homelab"
    return Path.home() / ".local" / "state" / "homelab"


def builder_state_dir() -> Path:
    return state_base_dir() / "builder"


def repo_root() -> Path:
    env_root = os.environ.get("HOMELAB_REPO_ROOT")
    return Path(env_root).resolve() if env_root else ROOT


def toolchain_hash() -> str:
    """Stable hash of the pinned toolchain definition (image tag / marker)."""
    h = hashlib.sha256()
    if TOOLCHAIN_DIR.is_dir():
        for path in sorted(p for p in TOOLCHAIN_DIR.rglob("*") if p.is_file()):
            rel = path.relative_to(TOOLCHAIN_DIR).as_posix()
            h.update(rel.encode())
            h.update(b"\0")
            h.update(hashlib.sha256(path.read_bytes()).hexdigest().encode())
            h.update(b"\n")
    return h.hexdigest()


def load_versions_env() -> dict[str, str]:
    values = opslib.read_env_file(ROOT / "versions.lock")
    values.update(opslib.read_env_file(TOOLCHAIN_DIR / "versions.env"))
    return values


def truth(value: object) -> bool:
    return str(value or "").lower() in ("yes", "true", "1", "y")


def run(
    argv: list[str],
    *,
    input_bytes: bytes | None = None,
    capture: bool = True,
    check: bool = False,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        argv,
        input=input_bytes,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        cwd=str(cwd) if cwd else None,
        env=merged,
        check=check,
        timeout=timeout,
    )


def which(name: str) -> str | None:
    return shutil.which(name)


def detect_package_manager() -> str | None:
    for pm, binary in (
        ("apt", "apt-get"),
        ("pacman", "pacman"),
        ("dnf", "dnf"),
        ("zypper", "zypper"),
    ):
        if shutil.which(binary):
            return pm
    return None


def install_command(pm: str | None, packages: list[str]) -> str:
    listed = " ".join(shlex.quote(p) for p in packages)
    if pm == "apt":
        return f"sudo apt-get update && sudo apt-get install -y {listed}"
    if pm == "pacman":
        return f"sudo pacman -S --needed --noconfirm {listed}"
    if pm == "dnf":
        return f"sudo dnf install -y {listed}"
    if pm == "zypper":
        return f"sudo zypper install -y {listed}"
    return "install these packages with your distribution package manager: " + listed


def packages_for(pm: str | None) -> dict[str, list[str]]:
    """Logical prerequisite -> package names for the detected package manager."""
    if pm == "apt":
        return {
            "client": ["openssh-client", "python3", "tar", "curl"],
            "qemu": ["qemu-system-x86", "qemu-utils"],
            "podman": ["podman"],
            "host_builder": ["qemu-system-x86", "qemu-utils", "curl", "tar"],
        }
    if pm == "pacman":
        return {
            "client": ["openssh", "python", "tar", "curl"],
            "qemu": ["qemu-full"],
            "podman": ["podman"],
            "host_builder": ["qemu-full", "curl", "tar"],
        }
    if pm == "dnf":
        return {
            "client": ["openssh-clients", "python3", "tar", "curl"],
            "qemu": ["qemu-kvm", "qemu-img"],
            "podman": ["podman"],
            "host_builder": ["qemu-kvm", "qemu-img", "curl", "tar"],
        }
    if pm == "zypper":
        return {
            "client": ["openssh-clients", "python3", "tar", "curl"],
            "qemu": ["qemu-x86", "qemu-tools"],
            "podman": ["podman"],
            "host_builder": ["qemu-x86", "qemu-tools", "curl", "tar"],
        }
    return {
        "client": ["openssh-client", "python3", "tar", "curl"],
        "qemu": ["qemu-system-x86_64", "qemu-img"],
        "podman": ["podman"],
        "host_builder": ["qemu-system-x86_64", "qemu-img", "curl", "tar"],
    }


def nested_fix_command(cpu_flag: str) -> str:
    module = "kvm_amd" if cpu_flag == "svm" else "kvm_intel"
    return (
        f"printf 'options {module} nested=1\\n' | sudo tee /etc/modprobe.d/kvm-nested.conf "
        f"&& sudo modprobe -r {module} && sudo modprobe {module} "
        "(a reboot is required if the module is in use)"
    )


def kvm_access_fix(pm: str | None) -> str:
    pkgs = packages_for(pm)["qemu"]
    return (
        "enable Intel VT-x/AMD-V in firmware, load KVM (`sudo modprobe kvm_intel` or `kvm_amd`), "
        f"install QEMU ({install_command(pm, pkgs)}), and add your user to the kvm group: "
        f'`sudo usermod -aG kvm "$USER"` then reconnect the SSH session'
    )


def latest_production_version() -> str:
    images = ROOT / "out" / "images"
    if not images.is_dir():
        return ""
    candidates = [
        p for p in images.glob("incusos-wifi-*.img") if not p.name.endswith("-test.img")
    ]
    if not candidates:
        return ""
    latest = max(candidates, key=lambda p: p.stat().st_mtime)
    return latest.name.removeprefix("incusos-wifi-").removesuffix(".img")


def sh_quote(value: str) -> str:
    return shlex.quote(value)


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)
