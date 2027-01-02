#!/usr/bin/env python3
"""Render OpenTofu variables, Ansible inventory and firewall policy from the
authoritative homelab service catalog (config/homelab.yaml).

Outputs under --out:
  tofu.tfvars.json
  inventory/hosts.yml
  inventory/group_vars/all.yml
  render.json
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mgmt" / "files"))
import opslib

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is required (python3-yaml)")

ACME_URLS = {
    "staging": "https://acme-staging-v02.api.letsencrypt.org/directory",
    "production": "https://acme-v02.api.letsencrypt.org/directory",
    # Test-only mode: issue a local internal CA certificate with no DNS/ACME
    # network traffic. Never used by a real site image.
    "internal": "",
}


def load_env_file(path):
    return opslib.read_env_file(path) if path else {}


def _role_guest(cfg, role):
    for name, guest in (cfg.get("guests") or {}).items():
        if (guest or {}).get("role") == role:
            return name, str((guest or {}).get("ipv4") or "")
    return "", ""


# Tailscale SNAT rewrites tailnet sources to 10.10.0.1; allow that and 100.64.0.0/10.
def firewall_rules_for(name, guest, cfg):
    rules = []
    role = guest.get("role")
    _, mgmt_ip = _role_guest(cfg, "management")
    _, caddy_ip = _role_guest(cfg, "caddy")
    _, hermes_ip = _role_guest(cfg, "hermes")
    if role == "caddy":
        rules += [
            {
                "proto": "tcp",
                "port": 80,
                "source": "100.64.0.0/10",
                "comment": "tailnet HTTP to HTTPS redirect",
            },
            {
                "proto": "tcp",
                "port": 80,
                "source": "10.10.0.1/32",
                "comment": "tailnet via host SNAT HTTP redirect",
            },
            {
                "proto": "tcp",
                "port": 443,
                "source": "100.64.0.0/10",
                "comment": "tailnet ingress only",
            },
            {
                "proto": "tcp",
                "port": 443,
                "source": "10.10.0.1/32",
                "comment": "tailnet via host SNAT",
            },
            {
                "proto": "tcp",
                "port": 9443,
                "source": "10.10.0.1/32",
                "comment": "LAN Roku HTTPS via host proxy",
            },
        ]
    elif role == "update_server":
        rules += [
            {
                "proto": "tcp",
                "port": 8080,
                "source": "10.10.0.1/32",
                "comment": "host update provider",
            },
            {
                "proto": "tcp",
                "port": 8080,
                "source": f"{mgmt_ip}/32",
                "comment": "management guest",
            },
        ]
    elif role == "dns":
        rules += [
            {
                "proto": "udp",
                "port": 53,
                "source": "100.64.0.0/10",
                "comment": "tailnet split DNS",
            },
            {
                "proto": "tcp",
                "port": 53,
                "source": "100.64.0.0/10",
                "comment": "tailnet split DNS",
            },
            {
                "proto": "udp",
                "port": 53,
                "source": f"{mgmt_ip}/32",
                "comment": "management guest",
            },
            {
                "proto": "tcp",
                "port": 53,
                "source": f"{mgmt_ip}/32",
                "comment": "management guest",
            },
            {
                "proto": "udp",
                "port": 53,
                "source": "10.10.0.1/32",
                "comment": "tailnet split DNS via host SNAT",
            },
            {
                "proto": "tcp",
                "port": 53,
                "source": "10.10.0.1/32",
                "comment": "tailnet split DNS via host SNAT",
            },
        ]
    elif role == "example":
        rules.append(
            {
                "proto": "tcp",
                "port": 8080,
                "source": f"{caddy_ip}/32",
                "comment": "Caddy proxy only",
            }
        )
    elif role == "monitoring":
        rules += [
            {
                "proto": "tcp",
                "port": 3000,
                "source": f"{caddy_ip}/32",
                "comment": "Caddy Grafana proxy only",
            },
            {
                "proto": "tcp",
                "port": 3100,
                "source": "10.10.0.1/32",
                "comment": "Incus server logging to Loki",
            },
        ]
    elif role == "jellyfin":
        rules += [
            {
                "proto": "tcp",
                "port": 8096,
                "source": f"{caddy_ip}/32",
                "comment": "Caddy proxy only",
            },
        ]
    elif role == "torq":
        rules.append(
            {
                "proto": "tcp",
                "port": 8080,
                "source": f"{caddy_ip}/32",
                "comment": "Caddy proxy only",
            }
        )
    elif role == "management":
        rules.append(
            {
                "proto": "tcp",
                "port": 22,
                "source": hermes_ip,
                "comment": "hermes deploy ssh",
            }
        )
    elif role == "hermes":
        rules += [
            {
                "proto": "tcp",
                "port": 9120,
                "source": f"{caddy_ip}/32",
                "comment": "Caddy proxy only",
            },
            {
                "proto": "tcp",
                "port": 22,
                "source": f"{mgmt_ip}/32",
                "comment": "management SSH provisioning",
            },
            {
                "proto": "tcp",
                "port": 22,
                "source": "100.64.0.0/10",
                "comment": "tailnet SSH",
            },
            {
                "proto": "tcp",
                "port": 5900,
                "source": "100.64.0.0/10",
                "comment": "tailnet VNC",
            },
            {
                "proto": "tcp",
                "port": 22,
                "source": "10.10.0.1/32",
                "comment": "tailnet SSH via host SNAT",
            },
            {
                "proto": "tcp",
                "port": 5900,
                "source": "10.10.0.1/32",
                "comment": "tailnet VNC via host SNAT",
            },
        ]
    return rules


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--homelab", default="config/homelab.yaml")
    ap.add_argument("--site-env", default="site.env")
    ap.add_argument("--hermes-pubkey", default=None)
    ap.add_argument("--out", default="out/render")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.homelab).read_text())
    site = load_env_file(args.site_env)

    lab_domain = site.get("LAB_DOMAIN") or cfg.get(
        "lab_domain", opslib.SITE_DEFAULTS["LAB_DOMAIN"]
    )
    dns_records = []
    for rec in cfg.get("dns_records", []) or []:
        name = str(rec.get("name", "")).strip()
        ip = str(rec.get("ip", "")).strip()
        if not ip and rec.get("guest"):
            ip = str(
                ((cfg.get("guests") or {}).get(rec["guest"]) or {}).get("ipv4", "")
            ).strip()
        if not name or not ip:
            raise SystemExit(f"invalid dns_records entry: {rec!r}")
        dns_records.append(
            {
                "name": name,
                "fqdn": f"{name}.{lab_domain}",
                "ip": ip,
                "comment": str(rec.get("comment", "")),
            }
        )
    test_profile = str(site.get("TEST_PROFILE", "false")).lower() in (
        "1",
        "true",
        "yes",
    )
    enable_hermes = str(site.get("ENABLE_HERMES", "true")).lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    hermes_connection = site.get("HERMES_ANSIBLE_CONNECTION", "ssh").strip() or "ssh"
    acme_mode = site.get("CADDY_ACME_MODE", opslib.SITE_DEFAULTS["CADDY_ACME_MODE"])
    if acme_mode not in ACME_URLS:
        raise SystemExit(f"unsupported CADDY_ACME_MODE: {acme_mode}")

    out = Path(args.out)
    (out / "inventory" / "group_vars").mkdir(parents=True, exist_ok=True)

    tofu_guests = {}
    hosts = {}
    groups = {}
    guest_roles = {}
    guest_ips = {}
    firewall = {}

    for name, g in cfg["guests"].items():
        deploy = bool(g.get("deploy_test")) if test_profile else True
        role = g.get("role", "base")
        if role == "hermes" and not enable_hermes:
            deploy = False
        guest_roles[name] = role
        guest_ips[name] = g["ipv4"]
        firewall[name] = firewall_rules_for(name, g, cfg)
        devices = g.get("devices", {}) or {}
        tofu_guests[name] = {
            "image": g.get("image", "images:debian/13"),
            "type": g.get("type", "container"),
            "ipv4": g["ipv4"],
            "cpu": str(g.get("cpu", "1")),
            "memory": g.get("memory", "512MiB"),
            "disk": g.get("disk", "4GiB"),
            "role": role,
            "deploy": deploy,
            "devices": devices,
        }
        if not deploy:
            continue
        hosts[name] = {
            "ansible_connection": "community.general.incus",
            "ansible_incus_remote": "atlas",
            "ansible_incus_project": "default",
            "ansible_incus_host": name,
            "ansible_user": "root",
            "ansible_python_interpreter": "/usr/bin/python3",
            "guest_ipv4": g["ipv4"],
            "guest_role": role,
        }
        # Hermes is a VM provisioned over SSH using its cloud-init key. The
        # QEMU bootstrap simulation can override this to the Incus agent
        # connection when the operator has no simulated tailnet route to the VM.
        if g.get("type") == "virtual-machine" and hermes_connection != "incus":
            hosts[name]["ansible_connection"] = "ssh"
            hosts[name]["ansible_host"] = g["ipv4"]
            hosts[name]["ansible_user"] = "root"
            hosts[name]["ansible_ssh_private_key_file"] = (
                "/root/.ssh/homelab_hermes_ed25519"
            )
        if deploy:
            groups.setdefault(f"role_{role}", []).append(name)

    services = []
    for svc in cfg.get("http_services", []):
        deploy = bool(svc.get("deploy_test")) if test_profile else True
        if svc.get("guest") == "hermes" and not enable_hermes:
            deploy = False
        if not deploy:
            continue
        item = dict(svc)
        if not item.get("backend_ip") and svc.get("kind") != "static":
            item["backend_ip"] = (
                (cfg.get("guests") or {}).get(svc.get("guest")) or {}
            ).get("ipv4", "")
        item["fqdn"] = f"{svc['host']}.{lab_domain}"
        services.append(item)

    hermes_pubkey = ""
    pubkey_path = (
        Path(args.hermes_pubkey)
        if args.hermes_pubkey
        else Path("/root/.ssh/homelab_hermes_ed25519.pub")
    )
    try:
        if pubkey_path.exists():
            hermes_pubkey = pubkey_path.read_text().strip()
    except (PermissionError, OSError):
        hermes_pubkey = ""
    tofu = {
        "lab_domain": lab_domain,
        "test_profile": test_profile,
        "guests": tofu_guests,
        "hermes_ssh_public_key": hermes_pubkey,
    }
    (out / "tofu.tfvars.json").write_text(json.dumps(tofu, indent=2) + "\n")

    inventory = {
        "all": {
            "hosts": hosts,
            "children": {
                g: {"hosts": {h: {} for h in hs}} for g, hs in sorted(groups.items())
            },
        }
    }
    (out / "inventory" / "hosts.yml").write_text(
        yaml.safe_dump(inventory, sort_keys=False)
    )

    versions = opslib.read_env_file(ROOT / "versions.lock", lower=True)

    caddy_name, caddy_ip = _role_guest(cfg, "caddy")
    mgmt_name, mgmt_ip = _role_guest(cfg, "management")
    update_name, update_ip = _role_guest(cfg, "update_server")
    example_name, example_ip = _role_guest(cfg, "example")
    _dns_name, dns_ip = _role_guest(cfg, "dns")
    defaults = opslib.SITE_DEFAULTS
    group_vars = {
        "lab_domain": lab_domain,
        "tofu_version": versions.get("tofu_version", "1.13.12"),
        "tofu_sha256": versions.get("tofu_sha256", ""),
        "incus_version": versions.get("incus_version", "7.8.0"),
        "incus_client_sha256": versions.get("incus_client_sha256", ""),
        "restic_version": versions.get("restic_version", "0.20.0"),
        "restic_sha256": versions.get("restic_sha256", ""),
        "hermes_agent_commit": versions.get("hermes_agent_commit", ""),
        "prometheus_version": versions.get("prometheus_version", ""),
        "prometheus_sha256": versions.get("prometheus_sha256", ""),
        "grafana_version": versions.get("grafana_version", ""),
        "grafana_sha256": versions.get("grafana_sha256", ""),
        "loki_version": versions.get("loki_version", ""),
        "loki_sha256": versions.get("loki_sha256", ""),
        "jellyfin_version": versions.get("jellyfin_version", ""),
        "jellyfin_ffmpeg_version": versions.get("jellyfin_ffmpeg_version", ""),
        "jellyfin_repo_key_sha256": versions.get("jellyfin_repo_key_sha256", ""),
        "torq_version": versions.get("torq_version", ""),
        "torq_image_digest": versions.get("torq_image_digest", ""),
        "torq_binary_sha256": versions.get("torq_binary_sha256", ""),
        "hermes_ssh_public_key": hermes_pubkey,
        "homelab_network": "homelab0",
        "management_name": mgmt_name or "mgmt",
        "site_hostname": site.get("SITE_HOSTNAME", defaults["SITE_HOSTNAME"]),
        "site_timezone": site.get("SITE_TIMEZONE", defaults["SITE_TIMEZONE"]),
        "update_server_url": site.get(
            "UPDATE_SERVER_URL", defaults["UPDATE_SERVER_URL"]
        ),
        "update_channel": site.get("UPDATE_CHANNEL", defaults["UPDATE_CHANNEL"]),
        "test_profile": test_profile,
        "guest_ips": guest_ips,
        "guest_roles": guest_roles,
        "guest_firewall": firewall,
        "http_services": services,
        "lan_https_services": [
            item for item in services if item.get("lan_https_port")
        ],
        "dns_records": dns_records,
        "caddy_name": site.get("CADDY_NAME", caddy_name or "caddy"),
        "caddy_ipv4": site.get("CADDY_IPV4", caddy_ip or "10.10.0.10"),
        "caddy_acme_mode": acme_mode,
        "caddy_acme_ca": ACME_URLS[acme_mode],
        "caddy_acme_email": site.get("CADDY_ACME_EMAIL", f"admin@{lab_domain}"),
        "management_ipv4": site.get("MGMT_IPV4", mgmt_ip or "10.10.0.2"),
        "update_server_name": site.get(
            "UPDATE_SERVER_NAME", update_name or "update-server"
        ),
        "update_server_ipv4": site.get("UPDATE_SERVER_IPV4", update_ip or "10.10.0.3"),
        "example_name": site.get("EXAMPLE_NAME", example_name or "test-app"),
        "example_ipv4": site.get("EXAMPLE_IPV4", example_ip or "10.10.0.60"),
        "dns_ipv4": site.get("DNS_IPV4", dns_ip or "10.10.0.53"),
    }
    (out / "inventory" / "group_vars" / "all.yml").write_text(
        yaml.safe_dump(group_vars, sort_keys=False)
    )
    (out / "render.json").write_text(
        json.dumps(
            {
                "lab_domain": lab_domain,
                "test_profile": test_profile,
                "services": services,
            },
            indent=2,
        )
        + "\n"
    )
    print(
        f"rendered config for {lab_domain} (test_profile={test_profile}, services={len(services)})"
    )


if __name__ == "__main__":
    main()
