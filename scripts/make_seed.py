#!/usr/bin/env python3
"""Render IncusOS install seed archives for the Wi-Fi appliance.

Modes:
  base        install trigger + non-secret layout, no credentials (for a publicly
              distributable image; pair with a separate SEED_DATA provisioning USB)
  test-wired  QEMU dry-run seed (virtio NIC, no Tailscale, no secrets)
  test-wifi   QEMU Wi-Fi dry-run seed (fixed test SSID/PSK, no Tailscale)
  test-tailnet  QEMU Wi-Fi dry-run seed that joins the real tailnet (consumes key)
  real        full site seed rendered from secrets/ and site.env

Secrets are only read for real mode and never printed.
"""

import argparse
import io
import json
import os
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mgmt" / "files"))
import opslib

SECRETS = ROOT / "secrets"
KEYS = ROOT / "keys"
SITE_ENV = ROOT / "site.env"

TEST_WIRED_MAC = "52:54:00:12:34:56"
TEST_WIFI_SSID = "incusos-test"
TEST_WIFI_PSK = "incusos-test-psk"


def read_secret(name: str) -> str:
    p = SECRETS / name
    if not p.exists():
        raise SystemExit(f"missing secret file: {p}")
    return p.read_text().strip()


def load_site_env() -> dict:
    env = {
        key: opslib.SITE_DEFAULTS[key]
        for key in (
            "SITE_HOSTNAME",
            "SITE_TIMEZONE",
            "LAB_DOMAIN",
            "UPDATE_SERVER_URL",
            "UPDATE_CHANNEL",
        )
    }
    env.update(opslib.read_env_file(SITE_ENV))
    return env


def admin_cert_pem() -> str:
    cert = KEYS / "admin-client.crt"
    if not cert.exists():
        raise SystemExit(
            f"missing admin client certificate {cert}; run scripts/gen_admin_cert.sh"
        )
    return cert.read_text()


def yaml_str(value: str) -> str:
    """Quote a scalar safely for YAML (JSON strings are valid YAML)."""
    return json.dumps(value)


def network_yaml(mode: str, env: dict) -> str:
    hostname = env["SITE_HOSTNAME"]
    timezone = env["SITE_TIMEZONE"]
    if mode == "test-wired":
        return (
            'version: "1"\n'
            "dns:\n"
            f"  hostname: {yaml_str(hostname)}\n"
            "time:\n"
            f"  timezone: {yaml_str(timezone)}\n"
            "interfaces:\n"
            "  - name: mgmt\n"
            f"    hwaddr: {yaml_str(TEST_WIRED_MAC)}\n"
            "    addresses:\n"
            "      - dhcp4\n"
            "    roles:\n"
            "      - management\n"
        )

    lines = [
        'version: "1"',
        "dns:",
        f"  hostname: {yaml_str(hostname)}",
        "time:",
        f"  timezone: {yaml_str(timezone)}",
        "interfaces:",
        "  - name: wifi",
        "    hwaddr: auto",
        "    addresses:",
        "      - dhcp4",
        "    # Higher metric than the wired port: Ethernet wins whenever it is plugged in.",
        "    route_metric: 600",
        "    required_for_online: ipv4",
        "    firewall_rules:",
        "      # Tailscale WireGuard direct connections (authenticated, encrypted)",
        "      - action: accept",
        "        protocol: udp",
        "        port: 41641",
        "      # Jellyfin HTTP for the LAN Roku client via the host proxy device",
        "      - action: accept",
        "        source: 192.168.1.0/24",
        "        protocol: tcp",
        "        port: 8096",
        "      # Drop everything else from the LAN; management is tailnet-only",
        "      - action: drop",
    ]
    if mode == "real":
        lines += [
            "  - name: ethernet",
            "    hwaddr: auto",
            "    addresses:",
            "      - dhcp4",
            "    route_metric: 100",
            '    required_for_online: "no"',
            "    firewall_rules:",
            "      # Wired LAN recovery path for reconfiguring Wi-Fi; the API still requires",
            "      # a trusted client certificate. RFC1918 sources only.",
            "      - action: accept",
            "        source: 192.168.0.0/16",
            "        protocol: tcp",
            "        port: 8443",
            "      - action: accept",
            "        source: 10.0.0.0/8",
            "        protocol: tcp",
            "        port: 8443",
            "      - action: accept",
            "        source: 172.16.0.0/12",
            "        protocol: tcp",
            "        port: 8443",
            "      - action: drop",
        ]
    return "\n".join(lines) + "\n"


def wifi_yaml(mode: str) -> str | None:
    if mode in ("test-wifi", "test-tailnet"):
        ssid, psk = TEST_WIFI_SSID, TEST_WIFI_PSK
    elif mode == "real":
        ssid = read_secret("wifi-ssid")
        psk = read_secret("wifi-password")
    else:
        return None
    return (
        'version: "1"\n'
        "interfaces:\n"
        "  - name: wifi\n"
        f"    ssid: {yaml_str(ssid)}\n"
        f"    passphrase: {yaml_str(psk)}\n"
    )


def install_yaml(mode: str, env: dict) -> str:
    lines = ['version: "1"', "force_reboot: true"]
    if mode == "real":
        lines += [
            "target:",
            "  bus: nvme",
            "  min_size: 50GiB",
        ]
    # Test modes also require Secure Boot + TPM: the test harness boots OVMF with
    # Secure Boot enabled and a swtpm TPM 2.0, and systemd-boot auto-enrols our
    # personal keys from \loader\keys\auto on first boot (Setup Mode -> reboot).
    return "\n".join(lines) + "\n"


def applications_yaml() -> str:
    return 'version: "1"\napplications:\n  - name: incus\n'


def incus_yaml(include_cert: bool) -> str:
    lines = ['version: "1"', "apply_defaults: true"]
    if include_cert:
        cert = admin_cert_pem().rstrip("\n")
        lines.append("preseed:")
        lines.append("  certificates:")
        lines.append("    - name: admin")
        lines.append("      type: client")
        lines.append("      description: Wi-Fi appliance admin client")
        lines.append("      certificate: |")
        for cert_line in cert.splitlines():
            lines.append("        " + cert_line)
    return "\n".join(lines) + "\n"


def services_yaml(mode: str) -> str | None:
    if mode not in ("real", "test-tailnet"):
        return None
    key = read_secret("tailscale-authkey")
    lines = [
        'version: "1"',
        "tailscale:",
        "  enabled: true",
        f"  auth_key: {yaml_str(key)}",
        "  port: 41641",
        "  advertised_routes:",
        "    - 10.10.0.0/24",
        "  accept_routes: false",
        "  accept_dns: false",
    ]
    return "\n".join(lines) + "\n"


def update_yaml(mode: str, env: dict) -> str:
    if mode != "real":
        return (
            'version: "1"\n'
            "auto_reboot: false\n"
            "channel: custom\n"
            "check_frequency: never\n"
        )
    return (
        'version: "1"\n'
        "auto_reboot: true\n"
        f"channel: {yaml_str(env['UPDATE_CHANNEL'])}\n"
        "check_frequency: 6h\n"
        "skip_startup_check: true\n"
        "maintenance_windows:\n"
        "  - start_hour: 3\n"
        "    start_minute: 30\n"
        "    end_hour: 5\n"
        "    end_minute: 0\n"
    )


def provider_yaml(mode: str, env: dict) -> str | None:
    if mode == "real":
        server_url = env["UPDATE_SERVER_URL"]
    elif mode in ("test-wired", "test-wifi", "test-tailnet"):
        server_url = os.environ.get(
            "TEST_UPDATE_SERVER_URL", opslib.SITE_DEFAULTS["UPDATE_SERVER_URL"]
        )
    else:
        return None
    return (
        'version: "1"\n'
        "name: images\n"
        "config:\n"
        f"  server_url: {yaml_str(server_url)}\n"
        f"  update_ca: {yaml_str((KEYS / 'update-ca.crt').read_text())}\n"
    )


def build_files(mode: str) -> dict[str, str]:
    env = load_site_env()
    files = {
        "install.yaml": install_yaml(mode, env),
        "applications.yaml": applications_yaml(),
        "incus.yaml": incus_yaml(include_cert=True),
        "update.yaml": update_yaml(mode, env),
    }
    if mode != "base":
        files["network.yaml"] = network_yaml(mode, env)
        wifi = wifi_yaml(mode)
        if wifi:
            files["wifi.yaml"] = wifi
    if mode in ("test-wired", "test-wifi", "test-tailnet"):
        files["kernel.yaml"] = (
            'version: "1"\nconsole:\n  - device: /dev/ttyS0\n    baud_rate: 115200\n'
        )
        probe = [
            "poweroff: true",
            "reboot_once: true",
            "guest_test: true",
        ]
        if mode == "test-wifi":
            probe += ["wifi_test: true", "ap_outage: true", "guest_test: true"]
        if mode == "test-tailnet":
            probe = [
                "poweroff: true",
                "reboot_once: false",
                "guest_test: false",
                "wifi_test: true",
                "ap_outage: false",
                "real_tailnet_test: true",
            ]
        if os.environ.get("TEST_AP_SAE") == "1":
            probe += ["ap_sae: true"]
        files["probe.yaml"] = "\n".join(probe) + "\n"
    services = services_yaml(mode)
    if services:
        files["services.yaml"] = services
    provider = provider_yaml(mode, env)
    if provider:
        files["provider.yaml"] = provider
    return files


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mode",
        choices=["base", "test-wired", "test-wifi", "test-tailnet", "real"],
        required=True,
    )
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--allow-placeholder",
        action="store_true",
        help="allow real mode with placeholder credentials",
    )
    parser.add_argument(
        "--site-env", default=None, help="site.env path (default: ./site.env)"
    )
    parser.add_argument(
        "--show-files", action="store_true", help="print rendered non-secret files"
    )
    args = parser.parse_args()
    if args.site_env:
        global SITE_ENV
        SITE_ENV = Path(args.site_env)

    if args.mode == "real" and not args.allow_placeholder:
        ssid = read_secret("wifi-ssid")
        psk = read_secret("wifi-password")
        key = read_secret("tailscale-authkey")
        if any(
            word in (ssid + " " + psk).lower()
            for word in ("dummy", "placeholder", "changeme", "example", "replace")
        ):
            raise SystemExit(
                "secrets/wifi-{ssid,password} look like placeholders; replace them or pass --allow-placeholder"
            )
        if any(
            word in key.lower()
            for word in ("replace", "dummy", "placeholder", "example")
        ):
            raise SystemExit("secrets/tailscale-authkey looks like a placeholder")

    files = build_files(args.mode)

    if args.show_files:
        for name, content in files.items():
            if name in ("wifi.yaml", "services.yaml", "provider.yaml"):
                print(f"== {name} (redacted)")
                continue
            print(f"== {name}")
            print(content)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out, "w", format=tarfile.USTAR_FORMAT) as tar:
        for name, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o600
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    os.chmod(out, 0o600)
    print(
        f"wrote {out} ({sum(len(v) for v in files.values())} bytes, files: {', '.join(files)})"
    )


if __name__ == "__main__":
    main()
