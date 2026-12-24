#!/usr/bin/env python3
"""Prepare and audit a dedicated least-privilege builder-host SSH account.

The client can only do rootless work: generate/reuse its SSH key, update its
local ~/.ssh/config, and verify the remote account over SSH. Privileged host
changes (packages, user/group creation, sshd Match restrictions, authorized
key placement/removal) are emitted as a self-contained root script for the
operator to run on the host; rerunning this task verifies the result.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from capabilities import Check, ProbeReport, parse_kv, print_report
from common import eprint, state_base_dir

DEFAULT_USER = "homelab-builder"
DEFAULT_PORTS = (2322, 2323, 2324, 2325)
DANGEROUS_GROUPS = {
    "root",
    "wheel",
    "sudo",
    "admin",
    "adm",
    "docker",
    "podman",
    "libvirt",
    "lxd",
    "incus-admin",
}
VALID_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
VALID_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class HostSetupError(RuntimeError):
    pass


def parse_ports(value: str) -> tuple[int, ...]:
    parts = [p for p in re.split(r"[\s,]+", value.strip()) if p]
    if not parts:
        raise HostSetupError("--permit-ports must contain at least one port")
    ports: list[int] = []
    for part in parts:
        try:
            port = int(part)
        except ValueError as exc:
            raise HostSetupError(f"invalid port: {part!r}") from exc
        if not 1 <= port <= 65535:
            raise HostSetupError(f"port out of range: {port}")
        if port not in ports:
            ports.append(port)
    return tuple(ports)


def permit_open_value(ports: tuple[int, ...]) -> str:
    return " ".join(f"127.0.0.1:{port}" for port in ports)


def default_key_path(target: str) -> Path:
    raw = "homelab-builder" if target == "local" else target.split("@")[-1]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("_") or "homelab-builder"
    return Path.home() / ".ssh" / f"{safe}_ed25519"


def resolve_target(target: str) -> dict[str, object]:
    if target == "local":
        return {
            "target": "local",
            "hostname": socket.gethostname(),
            "user": getpass.getuser(),
            "port": 22,
            "identity_files": [],
            "proxyjump": "none",
        }
    ssh = shutil.which("ssh")
    if not ssh:
        raise HostSetupError("ssh client not installed")
    proc = subprocess.run(
        [ssh, "-G", target],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise HostSetupError(
            f"ssh -G {target!r} failed: {(proc.stderr or '').strip()[-300:]}"
        )
    info: dict[str, object] = {
        "target": target,
        "hostname": target,
        "user": getpass.getuser(),
        "port": 22,
        "identity_files": [],
        "proxyjump": "none",
    }
    identities: list[str] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        key, _, value = line.partition(" ")
        value = value.strip()
        if key == "hostname":
            info["hostname"] = value
        elif key == "user":
            info["user"] = value
        elif key == "port":
            try:
                info["port"] = int(value)
            except ValueError:
                pass
        elif key == "proxyjump":
            info["proxyjump"] = value
        elif key == "identityfile":
            identities.append(value)
    info["identity_files"] = identities
    return info


def ensure_client_key(path: Path, comment: str) -> tuple[bool, str]:
    created = False
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    pub_path = Path(str(path) + ".pub")
    if not path.exists():
        keygen = shutil.which("ssh-keygen")
        if not keygen:
            raise HostSetupError("ssh-keygen not installed")
        proc = subprocess.run(
            [
                keygen,
                "-q",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                comment,
                "-f",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise HostSetupError(
                f"ssh-keygen failed: {(proc.stderr or proc.stdout).strip()[-300:]}"
            )
        created = True
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if pub_path.exists():
        pubkey = pub_path.read_text().strip()
    else:
        keygen = shutil.which("ssh-keygen")
        if not keygen:
            raise HostSetupError("ssh-keygen not installed")
        proc = subprocess.run(
            [keygen, "-y", "-f", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise HostSetupError(
                f"cannot read public key from {path} (is it passphrase-protected?): "
                + (proc.stderr or "").strip()[-200:]
            )
        pubkey = proc.stdout.strip()
    if not pubkey.startswith(("ssh-", "ecdsa-", "sk-")):
        raise HostSetupError(f"unexpected public key content from {path}")
    if "\n" in pubkey:
        raise HostSetupError(f"public key for {path} is not a single line")
    return created, pubkey


def run_ssh(
    resolved: dict[str, object],
    *,
    user: str,
    key_path: Path,
    command: str,
    timeout: float = 30,
) -> tuple[int, str, str]:
    ssh = shutil.which("ssh")
    if not ssh:
        raise HostSetupError("ssh client not installed")
    argv = [
        ssh,
        "-i",
        str(key_path),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]
    port = int(resolved.get("port") or 22)
    if port != 22:
        argv += ["-p", str(port)]
    proxyjump = str(resolved.get("proxyjump") or "none")
    if proxyjump and proxyjump != "none":
        argv += ["-J", proxyjump]
    argv += [f"{user}@{resolved['hostname']}", command]
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout:.0f}s"
    return proc.returncode, proc.stdout, proc.stderr


def audit_script(user: str) -> str:
    return f"""
USER_NAME={shlex.quote(user)}
printf 'login_user=%s\\n' "$(id -un)"
printf 'primary_group=%s\\n' "$(id -gn)"
printf 'groups=%s\\n' "$(id -nG)"
printf 'home=%s\\n' "$HOME"
if [ -e /dev/kvm ]; then printf 'kvm_exists=yes\\n'; else printf 'kvm_exists=no\\n'; fi
if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then printf 'kvm_rw=yes\\n'; else printf 'kvm_rw=no\\n'; fi
for b in bash ssh tar sha512sum sha256sum curl wget qemu-system-x86_64 qemu-img python3 sudo; do
  if command -v "$b" >/dev/null 2>&1; then printf '%s=yes\\n' "$b"; else printf '%s=no\\n' "$b"; fi
done
flags="$(grep -m1 -oE 'vmx|svm' /proc/cpuinfo 2>/dev/null || true)"
printf 'cpu_virt=%s\\n' "${{flags:-none}}"
nested=""
for f in /sys/module/kvm_intel/parameters/nested /sys/module/kvm_amd/parameters/nested; do
  if [ -r "$f" ]; then nested="$(cat "$f" 2>/dev/null || true)"; break; fi
done
printf 'nested=%s\\n' "${{nested:-missing}}"
if [ -r /etc/ssh/sshd_config ]; then printf 'sshd_config_readable=yes\\n'; else printf 'sshd_config_readable=no\\n'; fi
if grep -Eq "^[[:space:]]*Match[[:space:]]+User[[:space:]]+${{USER_NAME}}([[:space:]]|$)" /etc/ssh/sshd_config 2>/dev/null; then
  printf 'sshd_match=yes\\n'
else
  printf 'sshd_match=no\\n'
fi
restricted=yes
check_cfg() {{ grep -Eq "$1" /etc/ssh/sshd_config 2>/dev/null || restricted=no; }}
check_cfg '^[[:space:]]*AuthenticationMethods[[:space:]]+publickey([[:space:]]|$)'
check_cfg '^[[:space:]]*PubkeyAuthentication[[:space:]]+yes'
check_cfg '^[[:space:]]*PasswordAuthentication[[:space:]]+no'
check_cfg '^[[:space:]]*KbdInteractiveAuthentication[[:space:]]+no'
check_cfg '^[[:space:]]*AllowAgentForwarding[[:space:]]+no'
check_cfg '^[[:space:]]*AllowTcpForwarding[[:space:]]+local'
check_cfg '^[[:space:]]*PermitOpen[[:space:]]+127\\.0\\.0\\.1:2322'
check_cfg '^[[:space:]]*PermitListen[[:space:]]+none'
check_cfg '^[[:space:]]*GatewayPorts[[:space:]]+no'
check_cfg '^[[:space:]]*X11Forwarding[[:space:]]+no'
check_cfg '^[[:space:]]*PermitTTY[[:space:]]+no'
check_cfg '^[[:space:]]*PermitTunnel[[:space:]]+no'
check_cfg '^[[:space:]]*AllowStreamLocalForwarding[[:space:]]+no'
printf 'sshd_restricted=%s\\n' "$restricted"
if command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
  printf 'sudo_nopasswd=yes\\n'
else
  printf 'sudo_nopasswd=no\\n'
fi
"""


def _truth(value: object) -> bool:
    return str(value or "").lower() in ("yes", "true", "1", "y")


def evaluate_audit(
    facts: dict[str, str], user: str, ports: tuple[int, ...] = DEFAULT_PORTS
) -> ProbeReport:
    report = ProbeReport(f"Builder host account ({user})")
    login_user = facts.get("login_user", "unknown")
    report.checks.append(
        Check(
            "login user",
            login_user == user,
            login_user,
            ""
            if login_user == user
            else f"connect as {user} (SSH config/authorized_keys)",
        )
    )

    groups = sorted(set(facts.get("groups", "").split()))
    primary = facts.get("primary_group", "")
    dangerous = sorted(set(groups) & DANGEROUS_GROUPS)
    extras = sorted(set(groups) - {primary, "kvm"})
    groups_ok = not dangerous and not extras and "kvm" in groups
    if groups_ok:
        detail = " ".join(groups)
    else:
        bits = [" ".join(groups) or "(none)"]
        if dangerous:
            bits.append("dangerous=" + ",".join(dangerous))
        if extras:
            bits.append("extra=" + ",".join(extras))
        if "kvm" not in groups:
            bits.append("missing kvm")
        detail = "; ".join(bits)
    report.checks.append(
        Check(
            "least-privilege groups",
            groups_ok,
            detail,
            "" if groups_ok else f"sudo usermod --groups kvm {user}",
        )
    )

    sudo_nopasswd = _truth(facts.get("sudo_nopasswd"))
    report.checks.append(
        Check(
            "no passwordless sudo",
            not sudo_nopasswd,
            "passwordless sudo allowed" if sudo_nopasswd else "denied",
            "" if not sudo_nopasswd else f"remove sudo access for {user}",
        )
    )

    kvm_exists = _truth(facts.get("kvm_exists"))
    kvm_rw = _truth(facts.get("kvm_rw"))
    report.checks.append(
        Check(
            "KVM /dev/kvm writable",
            kvm_exists and kvm_rw,
            "read/write"
            if kvm_rw
            else ("present but not writable" if kvm_exists else "missing"),
            ""
            if kvm_exists and kvm_rw
            else "ensure kvm module is loaded and the account is in the kvm group (fresh login)",
        )
    )

    qemu_ok = _truth(facts.get("qemu-system-x86_64")) and _truth(facts.get("qemu-img"))
    report.checks.append(
        Check(
            "qemu-system-x86_64 + qemu-img",
            qemu_ok,
            "present" if qemu_ok else "missing",
            "" if qemu_ok else "install QEMU packages on the builder host",
        )
    )

    nested = str(facts.get("nested", "missing"))
    nested_ok = _truth(nested)
    report.checks.append(
        Check(
            "nested virtualization",
            nested_ok,
            f"nested={nested}",
            ""
            if nested_ok
            else "write /etc/modprobe.d/kvm-nested.conf with nested=1 and reload kvm_intel/kvm_amd or reboot",
        )
    )

    sshd_match = _truth(facts.get("sshd_match"))
    sshd_restricted = _truth(facts.get("sshd_restricted"))
    report.checks.append(
        Check(
            "sshd Match restrictions",
            sshd_match and sshd_restricted,
            "configured"
            if sshd_match and sshd_restricted
            else f"match={facts.get('sshd_match', 'no')} restricted={facts.get('sshd_restricted', 'no')}",
            ""
            if sshd_match and sshd_restricted
            else "run the generated privileged host setup script to install the managed sshd Match block",
        )
    )

    # Keep the permit port list meaningful even though the config check is
    # deliberately directive-based (ports are fixed in the managed block).
    report.facts = dict(facts)
    report.facts["permit_ports"] = permit_open_value(ports)
    return report


SETUP_SCRIPT_TEMPLATE = r"""#!/usr/bin/env bash
# Generated by ./bin/mise run builder:host:setup for @@TARGET@@
# Run on the builder host as root: sudo bash <this script>
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: run as root: sudo bash $0" >&2
  exit 1
fi

USER_NAME=@@USER@@
PUBKEY=@@PUBKEY@@
PERMIT_OPEN=@@PERMIT_OPEN@@

echo "== installing builder host packages"
if command -v pacman >/dev/null 2>&1; then
  pacman -S --needed --noconfirm qemu-full openssh curl tar python
elif command -v apt-get >/dev/null 2>&1; then
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y \
    qemu-system-x86 qemu-utils openssh-server openssh-client curl tar python3
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y qemu-kvm qemu-img openssh-server openssh-clients curl tar python3
elif command -v zypper >/dev/null 2>&1; then
  zypper --non-interactive install qemu-x86 qemu-tools openssh curl tar python3
else
  echo "WARN: unknown package manager; ensure qemu-system-x86_64, qemu-img, sshd, curl, tar and python3 are installed" >&2
fi

echo "== configuring kvm group and least-privilege account $USER_NAME"
if ! getent group kvm >/dev/null 2>&1; then
  groupadd --system kvm
fi
if id "$USER_NAME" >/dev/null 2>&1; then
  usermod --shell /bin/bash --groups kvm "$USER_NAME"
else
  useradd --create-home --user-group --shell /bin/bash --groups kvm "$USER_NAME"
fi
# Replace supplementary groups with kvm only (least privilege).
usermod --groups kvm "$USER_NAME"
usermod --lock "$USER_NAME" >/dev/null 2>&1 || true

USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
if [ -z "$USER_HOME" ] || [ ! -d "$USER_HOME" ]; then
  echo "ERROR: could not resolve home directory for $USER_NAME" >&2
  exit 1
fi
chmod 700 "$USER_HOME"
install -d -m 0700 -o "$USER_NAME" -g "$USER_NAME" "$USER_HOME/.ssh"
AK="$USER_HOME/.ssh/authorized_keys"
touch "$AK"
chown "$USER_NAME:$USER_NAME" "$AK"
chmod 600 "$AK"
if ! grep -qxF -- "$PUBKEY" "$AK"; then
  printf '%s\n' "$PUBKEY" >>"$AK"
fi

# Remove the builder client key from any other account's authorized_keys.
KEY_BLOB="$(printf '%s\n' "$PUBKEY" | awk '{print $1" "$2}')"
for home in /home/* /root; do
  [ -d "$home" ] || continue
  [ "$home" = "$USER_HOME" ] && continue
  ak="$home/.ssh/authorized_keys"
  [ -f "$ak" ] || continue
  if grep -qF -- "$KEY_BLOB" "$ak" 2>/dev/null; then
    tmp="$(mktemp)"
    grep -vF -- "$KEY_BLOB" "$ak" >"$tmp" || true
    cat "$tmp" >"$ak"
    rm -f "$tmp"
    echo "removed builder key from $ak"
  fi
done

echo "== installing sshd restrictions for $USER_NAME"
SSHD_CFG=/etc/ssh/sshd_config
if [ ! -f "$SSHD_CFG" ]; then
  echo "ERROR: $SSHD_CFG not found" >&2
  exit 1
fi
MARK_BEGIN='# BEGIN homelab-builder setup (managed)'
MARK_END='# END homelab-builder setup (managed)'
backup="$(mktemp)"
tmp="$(mktemp)"
cp -a "$SSHD_CFG" "$backup"
awk -v b="$MARK_BEGIN" -v e="$MARK_END" '
  $0 == b { skip = 1; next }
  $0 == e { skip = 0; next }
  !skip { print }
' "$SSHD_CFG" >"$tmp"
cat >>"$tmp" <<EOF_SSHD

$MARK_BEGIN
Match all
Match User $USER_NAME
    AuthenticationMethods publickey
    PubkeyAuthentication yes
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    AllowAgentForwarding no
    AllowTcpForwarding local
    PermitOpen $PERMIT_OPEN
    PermitListen none
    GatewayPorts no
    X11Forwarding no
    PermitTTY no
    PermitTunnel no
    AllowStreamLocalForwarding no
$MARK_END
EOF_SSHD
install -m 0644 "$tmp" "$SSHD_CFG"
if ! sshd -t; then
  cp -a "$backup" "$SSHD_CFG"
  rm -f "$backup" "$tmp"
  echo "ERROR: sshd -t failed; restored original sshd_config" >&2
  exit 1
fi
rm -f "$backup" "$tmp"

nested=""
for f in /sys/module/kvm_intel/parameters/nested /sys/module/kvm_amd/parameters/nested; do
  if [ -r "$f" ]; then nested="$(cat "$f" 2>/dev/null || true)"; break; fi
done
case "$nested" in
  1|Y|y|yes|true|True) ;;
  *)
    flag="$(grep -m1 -oE 'vmx|svm' /proc/cpuinfo 2>/dev/null || true)"
    if [ -n "$flag" ]; then
      mod=kvm_intel
      [ "$flag" = "svm" ] && mod=kvm_amd
      printf 'options %s nested=1\n' "$mod" >/etc/modprobe.d/kvm-nested.conf
      echo "NOTE: wrote /etc/modprobe.d/kvm-nested.conf; reload $mod or reboot to enable nested virtualization"
    fi
    ;;
esac

if command -v systemctl >/dev/null 2>&1; then
  systemctl reload sshd 2>/dev/null || systemctl reload ssh 2>/dev/null || true
elif command -v service >/dev/null 2>&1; then
  service sshd reload 2>/dev/null || service ssh reload 2>/dev/null || true
fi

echo "== verification"
id "$USER_NAME"
getent group kvm >/dev/null && echo "kvm group present"
if sudo -u "$USER_NAME" test -w /dev/kvm 2>/dev/null; then
  echo "KVM_OK"
else
  echo "WARN: $USER_NAME cannot write /dev/kvm yet (check kvm module and group login)"
fi
if command -v sshd >/dev/null 2>&1; then
  sshd -T -C user="$USER_NAME" 2>/dev/null | grep -E '^(allowtcpforwarding|permitopen|permittty|allowagentforwarding|x11forwarding|permittunnel|allowstreamlocalforwarding|permitlisten|authenticationmethods|passwordauthentication)' || true
fi
echo "Done. Re-run builder:host:setup on the client to verify the account."
"""


def render_setup_script(
    user: str, pubkey: str, ports: tuple[int, ...], target: str
) -> str:
    return (
        SETUP_SCRIPT_TEMPLATE.replace("@@TARGET@@", target)
        .replace("@@USER@@", shlex.quote(user))
        .replace("@@PUBKEY@@", shlex.quote(pubkey))
        .replace("@@PERMIT_OPEN@@", shlex.quote(permit_open_value(ports)))
    )


def render_ssh_config_block(
    alias: str,
    hostname: str,
    port: int,
    user: str,
    key_path: Path,
) -> str:
    home = str(Path.home())
    key_display = str(key_path)
    if key_display.startswith(home + os.sep):
        key_display = "~" + key_display[len(home) :]
    lines = ["Host " + alias, f"  HostName {hostname}"]
    if int(port) != 22:
        lines.append(f"  Port {port}")
    lines += [
        f"  User {user}",
        f"  IdentityFile {key_display}",
        "  IdentitiesOnly yes",
        "  StrictHostKeyChecking accept-new",
    ]
    return "\n".join(lines)


MANAGED_SSH_KEYS = {
    "hostname",
    "port",
    "user",
    "identityfile",
    "identitiesonly",
    "stricthostkeychecking",
}


def update_ssh_config_block(text: str, alias: str, block: str) -> tuple[str, bool]:
    lines = text.splitlines()
    out: list[str] = []
    found = False
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.lower().startswith("host "):
            hosts = stripped.split()[1:]
            if alias in hosts:
                found = True
                i += 1
                preserved: list[str] = []
                while i < len(lines) and not lines[i].strip().lower().startswith(
                    "host "
                ):
                    old = lines[i]
                    old_stripped = old.strip()
                    if old_stripped.startswith("#") or not old_stripped:
                        if old_stripped:
                            preserved.append(old)
                    else:
                        key = old_stripped.split()[0].rstrip("=").lower()
                        if key not in MANAGED_SSH_KEYS:
                            preserved.append(old)
                    i += 1
                out.extend(block.splitlines())
                out.extend(preserved)
                continue
        out.append(line)
        i += 1
    if not found:
        if out and out[-1].strip():
            out.append("")
        out.extend(block.splitlines())
    new_text = "\n".join(out).rstrip() + "\n"
    return new_text, new_text.strip() != text.strip()


def write_private_file(path: Path, content: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Generate/audit a dedicated least-privilege builder-host SSH user; "
            "prints a root setup script for the parts the client cannot do"
        )
    )
    parser.add_argument(
        "--host",
        default=None,
        help=(
            "builder host SSH alias or user@host "
            "(default: $HOMELAB_BUILDER_HOST or local)"
        ),
    )
    parser.add_argument(
        "--user",
        default=DEFAULT_USER,
        help=f"dedicated builder account name (default: {DEFAULT_USER})",
    )
    parser.add_argument(
        "--key",
        default=None,
        help="client SSH key path (default: ~/.ssh/<host>_ed25519)",
    )
    parser.add_argument(
        "--permit-ports",
        default=",".join(str(p) for p in DEFAULT_PORTS),
        help="ports allowed in sshd PermitOpen (default: 2322,2323,2324,2325)",
    )
    parser.add_argument(
        "--alias",
        default=None,
        help="SSH config Host alias to write/update with --write-ssh-config",
    )
    parser.add_argument(
        "--write-ssh-config",
        action="store_true",
        help="create/update a Host block in ~/.ssh/config for the account",
    )
    args = parser.parse_args(argv)

    target = args.host or os.environ.get("HOMELAB_BUILDER_HOST") or "local"
    user = args.user
    if not VALID_USER_RE.match(user):
        eprint(f"ERROR: invalid Unix user name: {user!r}")
        return 2
    try:
        ports = parse_ports(args.permit_ports)
        resolved = resolve_target(target)
    except HostSetupError as exc:
        eprint(f"ERROR: {exc}")
        return 2

    key_path = Path(args.key).expanduser() if args.key else default_key_path(target)
    try:
        created, pubkey = ensure_client_key(
            key_path, f"hermes@{target}-homelab-builder"
        )
    except HostSetupError as exc:
        eprint(f"ERROR: {exc}")
        return 2

    print(f"== Builder host account setup ({target})")
    print(f"  address    : {resolved['hostname']} (ssh port {resolved['port']})")
    print(f"  account    : {user}")
    print(
        f"  client key : {key_path} ({'created' if created else 'existing'}, mode 0600)"
    )
    print(f"  public key : {pubkey}")
    print(f"  permit     : {permit_open_value(ports)}")

    alias = args.alias or (target if VALID_ALIAS_RE.match(target) else "")
    if alias:
        block = render_ssh_config_block(
            alias,
            str(resolved["hostname"]),
            int(resolved["port"]),
            user,
            key_path,
        )
        config_path = Path.home() / ".ssh" / "config"
        existing = config_path.read_text() if config_path.exists() else ""
        identities = [
            Path(str(p)).expanduser().resolve()
            for p in resolved.get("identity_files", [])
        ]
        matches = str(resolved.get("user")) == user and key_path.resolve() in identities
        if args.write_ssh_config:
            new_text, changed = update_ssh_config_block(existing, alias, block)
            if changed:
                write_private_file(config_path, new_text)
                print(f"  ssh config : updated ~/.ssh/config Host {alias}")
            else:
                print(f"  ssh config : ~/.ssh/config Host {alias} already up to date")
        elif matches:
            print(
                f"  ssh config : alias {alias!r} already uses {user} + {key_path.name}"
            )
        else:
            print(
                "  ssh config : recommended block (pass --write-ssh-config to apply):"
            )
            for line in block.splitlines():
                print(f"    {line}")

    if target == "local":
        print(
            "  [FAIL] local target: the privileged setup steps must be run on "
            "this machine as root"
        )
        facts = None
    else:
        rc, stdout, stderr = run_ssh(
            resolved,
            user=user,
            key_path=key_path,
            command=audit_script(user),
        )
        if rc == 0:
            facts = parse_kv(stdout)
        else:
            facts = None
            err = (stderr or stdout).strip().splitlines()
            detail = err[-1] if err else f"ssh exited {rc}"
            print(f"  [FAIL] SSH as {user}@{resolved['hostname']}: {detail}")

    if facts is not None:
        report = evaluate_audit(facts, user, ports)
        print()
        print_report(report)
        if report.ok:
            print()
            print(f"[OK] least-privilege builder account {user!r} is ready on {target}")
            print(
                f"Next: ./bin/mise run builder:create --host {target} "
                f"--ssh-port {ports[0]}"
            )
            return 0

    script = render_setup_script(user, pubkey, ports, target)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", target).strip("_") or "host"
    script_path = state_base_dir() / f"host-setup-{safe}.sh"
    write_private_file(script_path, script)
    state_base_dir().chmod(0o700)

    print()
    print("== Privileged host setup required (cannot run rootless on the client)")
    print(f"Script written to: {script_path}")
    print(
        "Copy it to the host and run it with sudo, or run it locally on the host:\n"
        f"  scp {script_path} <admin-user>@{resolved['hostname']}:/tmp/{script_path.name}\n"
        f"  ssh -t <admin-user>@{resolved['hostname']} "
        f"'sudo bash /tmp/{script_path.name} && rm -f /tmp/{script_path.name}'"
    )
    print()
    print("--- begin host setup script ---")
    print(script.rstrip())
    print("--- end host setup script ---")
    print()
    print(f"Then re-run: ./bin/mise run builder:host:setup -- --host {target}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
