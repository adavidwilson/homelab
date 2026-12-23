#!/usr/bin/env python3
"""Lightweight deployment health checks executed inside the management guest.

Prints a JSON object mapping check name to pass/fail. No secrets are read.
"""

import json
import subprocess
import sys
from pathlib import Path


def sh(cmd, timeout=60):
    p = subprocess.run(
        cmd, check=False, text=True, capture_output=True, timeout=timeout
    )
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def load_site_env():
    env = {}
    path = Path("/srv/homelab/site.env")
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return env
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_lab_domain():
    site_domain = load_site_env().get("LAB_DOMAIN")
    if site_domain:
        return str(site_domain)
    try:
        import yaml

        cfg = yaml.safe_load(Path("/srv/homelab/config/homelab.yaml").read_text())
        return str(cfg.get("lab_domain", "lab.example.com"))
    except Exception:  # noqa: BLE001 - health check falls back to the site domain
        return "lab.example.com"


def load_dns_records():
    try:
        import yaml

        cfg = yaml.safe_load(Path("/srv/homelab/config/homelab.yaml").read_text())
        return [
            (str(r["name"]), str(r["ip"]))
            for r in (cfg.get("dns_records") or [])
            if r.get("name") and r.get("ip")
        ]
    except Exception:  # noqa: BLE001 - optional extra records
        return []


def main():
    result = {}

    rc, out, _ = sh(["incus", "list", "--format", "csv", "-c", "ns"])
    result["incus_api"] = "pass" if rc == 0 else "fail"
    lines = [l.split(",") for l in out.splitlines() if l]
    states = {row[0]: row[1] for row in lines if len(row) >= 2}

    for name in ("mgmt", "update-server", "caddy", "dns", "test-app"):
        if name in states:
            result[f"guest_{name}"] = "pass" if states[name] == "RUNNING" else "fail"

    if "update-server" in states:
        rc, _, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "update-server",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "http://127.0.0.1:8080/os/",
            ]
        )
        result["update_server_http"] = "pass" if rc == 0 else "fail"

    if "dns" in states:
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "dns",
                "--",
                "systemctl",
                "is-active",
                "homelab-dns",
            ]
        )
        result["dns_service"] = "pass" if rc == 0 and out == "active" else "fail"
        lab_domain = load_lab_domain()
        for check_name, label in (
            ("dns_query_caddy", "caddy"),
            ("dns_query_test", "test"),
            ("dns_query_wildcard", "wildcard-probe"),
        ):
            rc, out, _ = sh(
                [
                    "incus",
                    "exec",
                    "-T",
                    "dns",
                    "--",
                    "dig",
                    "+short",
                    "@127.0.0.1",
                    f"{label}.{lab_domain}",
                    "A",
                ]
            )
            result[check_name] = (
                "pass" if rc == 0 and "10.10.0.10" in out.split() else "fail"
            )
        for rec_name, rec_ip in load_dns_records():
            rc, out, _ = sh(
                [
                    "incus",
                    "exec",
                    "-T",
                    "dns",
                    "--",
                    "dig",
                    "+short",
                    "@127.0.0.1",
                    f"{rec_name}.{lab_domain}",
                    "A",
                ]
            )
            result[f"dns_query_{rec_name.replace('-', '_')}"] = (
                "pass" if rc == 0 and rec_ip in out.split() else "fail"
            )

    if "test-app" in states:
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "test-app",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "http://127.0.0.1:8080/",
            ]
        )
        result["test_app_backend"] = (
            "pass" if rc == 0 and "Homelab HTTPS ingress test: OK" in out else "fail"
        )

    if "caddy" in states:
        rc, out, _ = sh(["incus", "exec", "-T", "caddy", "--", "ss", "-ltn"])
        result["caddy_https_listener"] = (
            "pass" if rc == 0 and ":443 " in out else "fail"
        )
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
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
            ]
        )
        target = f"https://caddy.{lab_domain}/"
        result["caddy_http_redirect"] = (
            "pass"
            if rc == 0 and out.split()[:1] in (["301"], ["308"]) and out.split()[1:2] == [target]
            else "fail"
        )
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "caddy",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "http://10.10.0.60:8080/",
            ]
        )
        result["test_app_via_caddy"] = (
            "pass" if rc == 0 and "Homelab HTTPS ingress test: OK" in out else "fail"
        )

    if "hermes" in states:
        result["guest_hermes"] = "pass" if states["hermes"] == "RUNNING" else "fail"
        rc, out, _ = sh(
            ["incus", "exec", "-T", "hermes", "--", "systemctl", "is-active", "ssh"]
        )
        result["hermes_ssh_service"] = "pass" if rc == 0 and out == "active" else "fail"
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "hermes",
                "--",
                "systemctl",
                "is-active",
                "hermes-vnc",
            ]
        )
        result["hermes_vnc_service"] = "pass" if rc == 0 and out == "active" else "fail"
        rc, out, _ = sh(["incus", "exec", "-T", "hermes", "--", "ss", "-ltn"])
        result["hermes_ssh_listener"] = "pass" if rc == 0 and ":22 " in out else "fail"
        result["hermes_vnc_listener"] = (
            "pass" if rc == 0 and ":5900 " in out else "fail"
        )
        rc, _, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "hermes",
                "--",
                "test",
                "-f",
                "/home/hermes/.hermes/.homelab-installed",
            ]
        )
        result["hermes_agent_installed"] = "pass" if rc == 0 else "fail"

    print(json.dumps(result, indent=2))
    return 0 if all(v == "pass" for v in result.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
