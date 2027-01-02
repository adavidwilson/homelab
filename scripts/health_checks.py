#!/usr/bin/env python3
"""Lightweight deployment health checks executed inside the management guest.

Prints a JSON object mapping check name to pass/fail. No secrets are read.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mgmt" / "files"))
import opslib

HERMES_HOST_KEY_FILE = "/var/lib/homelab/hermes_ssh_host_key.pub"


def sh(cmd, timeout=60):
    p = subprocess.run(
        cmd, check=False, text=True, capture_output=True, timeout=timeout
    )
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def load_site_env():
    return opslib.read_env_file("/srv/homelab/site.env")


def load_lab_domain():
    site_domain = load_site_env().get("LAB_DOMAIN")
    if site_domain:
        return str(site_domain)
    try:
        import yaml

        cfg = yaml.safe_load(Path("/srv/homelab/config/homelab.yaml").read_text())
        return str(cfg.get("lab_domain", opslib.SITE_DEFAULTS["LAB_DOMAIN"]))
    except Exception:  # noqa: BLE001 - health check falls back to the site domain
        return opslib.SITE_DEFAULTS["LAB_DOMAIN"]


def load_dns_records():
    try:
        import yaml

        cfg = yaml.safe_load(Path("/srv/homelab/config/homelab.yaml").read_text())
        guests = cfg.get("guests") or {}
        records = []
        for rec in cfg.get("dns_records") or []:
            ip = rec.get("ip") or (
                (guests.get(rec.get("guest")) or {}).get("ipv4")
                if rec.get("guest")
                else None
            )
            if rec.get("name") and ip:
                records.append((str(rec["name"]), str(ip)))
        return records
    except Exception:  # noqa: BLE001 - optional extra records
        return []


def load_catalog():
    candidates = [
        Path("/srv/homelab/config/homelab.yaml"),
        Path(__file__).resolve().parent.parent / "config" / "homelab.yaml",
    ]
    for path in candidates:
        if not path.exists():
            continue
        try:
            import yaml

            return yaml.safe_load(path.read_text()) or {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def catalog_guest_ip(role_or_name: str) -> str:
    guests = load_catalog().get("guests") or {}
    guest = guests.get(role_or_name)
    if not isinstance(guest, dict):
        guest = next(
            (
                g
                for g in guests.values()
                if isinstance(g, dict) and g.get("role") == role_or_name
            ),
            {},
        )
    return str(guest.get("ipv4") or "")


def load_catalog_guests():
    guests = load_catalog().get("guests") or {}
    return [str(name) for name in guests] if isinstance(guests, dict) else []


def enabled_catalog_guests():
    names = load_catalog_guests()
    env = load_site_env()
    hermes_enabled = str(env.get("ENABLE_HERMES", "true")).lower() not in (
        "false",
        "0",
        "no",
        "off",
    )
    if not hermes_enabled:
        names = [name for name in names if name != "hermes"]
    return names


def catalog_guest_checks(states, catalog=None):
    names = load_catalog_guests() if catalog is None else catalog
    return {
        f"guest_{name}": "pass" if states.get(name) == "RUNNING" else "fail"
        for name in names
    }


def fetch_hermes_host_key():
    hermes_ip = catalog_guest_ip("hermes")
    if not hermes_ip:
        return None
    rc, out, _ = sh(["ssh-keyscan", "-T", "5", "-t", "ed25519", hermes_ip], timeout=15)
    if rc != 0:
        return None
    for line in out.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and len(line.split()) >= 3:
            return line
    return None


def verify_hermes_host_key(pin_path=HERMES_HOST_KEY_FILE):
    current = fetch_hermes_host_key()
    if not current:
        return False
    current_key = " ".join(current.split()[1:3])
    try:
        pinned_lines = Path(pin_path).read_text().splitlines()
    except OSError:
        pinned_lines = []
    pinned_key = None
    for line in pinned_lines:
        parts = line.strip().split()
        if len(parts) >= 3 and not line.strip().startswith("#"):
            pinned_key = " ".join(parts[1:3])
            break
    if pinned_key is None:
        try:
            path = Path(pin_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(current + "\n")
            os.chmod(path, 0o600)
        except OSError:
            return False
        pinned_key = current_key
    return pinned_key == current_key


def main():
    result = {}

    rc, out, _ = sh(["incus", "list", "--format", "csv", "-c", "ns"])
    result["incus_api"] = "pass" if rc == 0 else "fail"
    lines = [l.split(",") for l in out.splitlines() if l]
    states = {row[0]: row[1] for row in lines if len(row) >= 2}

    result.update(catalog_guest_checks(states, enabled_catalog_guests()))

    lab_domain = load_lab_domain()

    if states.get("monitoring") == "RUNNING":
        result["guest_monitoring"] = "pass"
        for svc in ("prometheus", "grafana", "loki"):
            rc, out, _ = sh(
                [
                    "incus",
                    "exec",
                    "-T",
                    "monitoring",
                    "--",
                    "systemctl",
                    "is-active",
                    svc,
                ]
            )
            result[f"monitoring_{svc}_service"] = (
                "pass" if rc == 0 and out == "active" else "fail"
            )
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "http://127.0.0.1:9090/-/ready",
            ]
        )
        result["prometheus_ready"] = "pass" if rc == 0 and "Ready" in out else "fail"
        loki_ready = False
        for attempt in range(7):
            rc, out, _ = sh(
                [
                    "incus",
                    "exec",
                    "-T",
                    "monitoring",
                    "--",
                    "curl",
                    "-fsS",
                    "--max-time",
                    "5",
                    "http://127.0.0.1:3100/ready",
                ]
            )
            if rc == 0 and out.strip() == "ready":
                loki_ready = True
                break
            if attempt < 6:
                time.sleep(5)
        result["loki_ready"] = "pass" if loki_ready else "fail"
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "http://127.0.0.1:3000/api/health",
            ]
        )
        try:
            gh = json.loads(out)
            grafana_ok = rc == 0 and gh.get("database") == "ok"
        except Exception:  # noqa: BLE001
            grafana_ok = False
        result["grafana_ready"] = "pass" if grafana_ok else "fail"
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "curl",
                "-sS",
                "--max-time",
                "5",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "http://127.0.0.1:3000/api/search",
            ]
        )
        result["grafana_login_required"] = (
            "pass" if rc == 0 and out.strip() == "401" else "fail"
        )
        rc, _, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "test",
                "-s",
                "/etc/grafana/admin-password",
            ]
        )
        result["grafana_admin_password_generated"] = "pass" if rc == 0 else "fail"
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "sh",
                "-c",
                (
                    "pw=$(cat /etc/grafana/admin-password); "
                    "curl -fsS --max-time 5 -u admin:$pw http://127.0.0.1:3000/api/datasources"
                ),
            ]
        )
        try:
            datasources = json.loads(out)
            ds_names = {str(d.get("name")) for d in datasources if isinstance(d, dict)}
        except Exception:  # noqa: BLE001
            ds_names = set()
        result["grafana_datasources"] = (
            "pass" if {"Prometheus", "Loki"} <= ds_names else "fail"
        )
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "sh",
                "-c",
                (
                    "pw=$(cat /etc/grafana/admin-password); "
                    "curl -fsS --max-time 5 -u admin:$pw "
                    "'http://127.0.0.1:3000/api/search?type=dash-db'"
                ),
            ]
        )
        try:
            dashboards = json.loads(out)
            dash_titles = {
                str(d.get("title")) for d in dashboards if isinstance(d, dict)
            }
        except Exception:  # noqa: BLE001
            dash_titles = set()
        result["grafana_dashboards"] = "pass" if dash_titles == {"Incus"} else "fail"
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "sh",
                "-c",
                (
                    "test -s /etc/prometheus/tls/incus-host.crt && "
                    "test -s /etc/prometheus/tls/metrics.crt && "
                    "test -s /etc/prometheus/tls/metrics.key"
                ),
            ]
        )
        result["monitoring_tls_files_present"] = "pass" if rc == 0 else "fail"
        rc, _, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "sh",
                "-c",
                (
                    "grep -q -- '--storage.tsdb.retention.time=30d' "
                    "/etc/systemd/system/prometheus.service && "
                    "grep -q 'retention_period: 336h' /etc/loki/loki-config.yaml"
                ),
            ]
        )
        result["monitoring_retention_config"] = "pass" if rc == 0 else "fail"
        rc, out, _ = sh(["incus", "exec", "-T", "monitoring", "--", "ss", "-ltn"])
        result["monitoring_listeners"] = (
            "pass"
            if rc == 0 and "127.0.0.1:9090" in out and ":3100" in out and ":3000" in out
            else "fail"
        )
        rc, _, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "sh",
                "-c",
                (
                    "if curl -s --max-time 3 -k https://10.10.0.1:8443/1.0 >/dev/null 2>&1; "
                    "then exit 1; else exit 0; fi"
                ),
            ],
            timeout=15,
        )
        result["monitoring_host_api_blocked"] = "pass" if rc == 0 else "fail"
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "curl",
                "-sS",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "--max-time",
                "5",
                "--cacert",
                "/etc/prometheus/tls/incus-host.crt",
                "--resolve",
                "atlas:8444:10.10.0.1",
                "https://atlas:8444/1.0/metrics",
            ]
        )
        result["incus_metrics_requires_cert"] = (
            "pass" if rc == 0 and out.strip() in ("401", "403") else "fail"
        )
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "--get",
                "--data-urlencode",
                'query=up{job="incus"}',
                "http://127.0.0.1:9090/api/v1/query",
            ]
        )
        try:
            q = json.loads(out)
            vals = [
                r.get("value", [None, None])[1]
                for r in q.get("data", {}).get("result", [])
                if isinstance(r, dict)
            ]
            target_up = (
                q.get("status") == "success"
                and bool(vals)
                and all(v == "1" for v in vals)
            )
        except Exception:  # noqa: BLE001
            target_up = False
        result["prometheus_incus_target_up"] = "pass" if target_up else "fail"
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "monitoring",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "--get",
                "--data-urlencode",
                'query={app="incus",instance="incus"}',
                "--data-urlencode",
                "limit=1",
                "http://127.0.0.1:3100/loki/api/v1/query_range",
            ]
        )
        try:
            lq = json.loads(out)
            logs_present = lq.get("status") == "success" and bool(
                lq.get("data", {}).get("result")
            )
        except Exception:  # noqa: BLE001
            logs_present = False
        result["incus_logs_in_loki"] = "pass" if logs_present else "fail"
    else:
        result["guest_monitoring"] = "fail"
        for check in (
            "monitoring_prometheus_service",
            "monitoring_grafana_service",
            "monitoring_loki_service",
            "prometheus_ready",
            "loki_ready",
            "grafana_ready",
            "grafana_login_required",
            "grafana_admin_password_generated",
            "grafana_datasources",
            "grafana_dashboards",
            "monitoring_tls_files_present",
            "monitoring_retention_config",
            "monitoring_listeners",
            "monitoring_host_api_blocked",
            "incus_metrics_requires_cert",
            "prometheus_incus_target_up",
            "incus_logs_in_loki",
        ):
            result[check] = "fail"

    if "jellyfin" in states:
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "jellyfin",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "http://127.0.0.1:8096/health",
            ]
        )
        result["jellyfin_health"] = "pass" if rc == 0 and "Healthy" in out else "fail"
        rc, _, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "jellyfin",
                "--",
                "test",
                "-s",
                "/etc/jellyfin-admin-password",
            ]
        )
        result["jellyfin_admin_password_generated"] = "pass" if rc == 0 else "fail"
        if "caddy" in states:
            rc, out, _ = sh(
                [
                    "incus",
                    "exec",
                    "-T",
                    "caddy",
                    "--",
                    "curl",
                    "-ksS",
                    "--max-time",
                    "5",
                    "--resolve",
                    f"jellyfin.{lab_domain}:443:127.0.0.1",
                    f"https://jellyfin.{lab_domain}/health",
                ]
            )
            result["jellyfin_via_caddy"] = (
                "pass" if rc == 0 and "Healthy" in out else "fail"
            )
            rc, out, _ = sh(
                [
                    "incus",
                    "exec",
                    "-T",
                    "caddy",
                    "--",
                    "curl",
                    "-ksS",
                    "--max-time",
                    "5",
                    "--resolve",
                    f"jellyfin.{lab_domain}:9443:127.0.0.1",
                    f"https://jellyfin.{lab_domain}:9443/health",
                ]
            )
            result["jellyfin_lan_tls"] = (
                "pass" if rc == 0 and "Healthy" in out else "fail"
            )

    if "torq" in states:
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "torq",
                "--",
                "systemctl",
                "is-active",
                "torq",
            ]
        )
        result["torq_service"] = (
            "pass" if rc == 0 and out.strip() == "active" else "fail"
        )
        rc, _, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "torq",
                "--",
                "curl",
                "-fsS",
                "--max-time",
                "5",
                "http://127.0.0.1:8080/healthz",
            ]
        )
        result["torq_health"] = "pass" if rc == 0 else "fail"
        if "caddy" in states:
            rc, out, _ = sh(
                [
                    "incus",
                    "exec",
                    "-T",
                    "caddy",
                    "--",
                    "curl",
                    "-ksS",
                    "--max-time",
                    "5",
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{http_code}",
                    "--resolve",
                    f"torq.{lab_domain}:443:127.0.0.1",
                    f"https://torq.{lab_domain}/healthz",
                ]
            )
            result["torq_via_caddy"] = (
                "pass" if rc == 0 and out.strip() == "200" else "fail"
            )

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
            ("dns_query_jellyfin", "jellyfin"),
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
                "pass"
                if rc == 0 and catalog_guest_ip("caddy") in out.split()
                else "fail"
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
            if rc == 0
            and out.split()[:1] in (["301"], ["308"])
            and out.split()[1:2] == [target]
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
                f"http://{catalog_guest_ip('test-app')}:8080/",
            ]
        )
        result["test_app_via_caddy"] = (
            "pass" if rc == 0 and "Homelab HTTPS ingress test: OK" in out else "fail"
        )
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "caddy",
                "--",
                "curl",
                "-ksS",
                "--max-time",
                "5",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "--resolve",
                f"grafana.{lab_domain}:443:127.0.0.1",
                f"https://grafana.{lab_domain}/api/health",
            ]
        )
        result["grafana_via_caddy"] = (
            "pass" if rc == 0 and out.strip() == "200" else "fail"
        )
        rc, out, _ = sh(
            [
                "incus",
                "exec",
                "-T",
                "caddy",
                "--",
                "curl",
                "-ksS",
                "--max-time",
                "5",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "--resolve",
                f"grafana.{lab_domain}:443:127.0.0.1",
                f"https://grafana.{lab_domain}/api/search",
            ]
        )
        result["grafana_login_required_caddy"] = (
            "pass" if rc == 0 and out.strip() == "401" else "fail"
        )
        for svc_name in ("prometheus", "loki"):
            rc, out, _ = sh(
                [
                    "incus",
                    "exec",
                    "-T",
                    "caddy",
                    "--",
                    "curl",
                    "-ksS",
                    "--max-time",
                    "5",
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{http_code}",
                    "--resolve",
                    f"{svc_name}.{lab_domain}:443:127.0.0.1",
                    f"https://{svc_name}.{lab_domain}/",
                ]
            )
            result[f"{svc_name}_not_exposed_caddy"] = (
                "pass" if rc == 0 and out.strip() == "404" else "fail"
            )

    if "hermes" in states:
        result["guest_hermes"] = "pass" if states["hermes"] == "RUNNING" else "fail"
        result["hermes_ssh_host_key"] = "pass" if verify_hermes_host_key() else "fail"
        remote = (
            "printf 'ssh=%s\\n' \"$(systemctl is-active ssh || true)\"; "
            "printf 'vnc=%s\\n' \"$(systemctl is-active hermes-vnc || true)\"; "
            "ss -ltn | grep -q ':22 ' && echo ssh_listener=1 || echo ssh_listener=0; "
            "ss -ltn | grep -q ':5900 ' && echo vnc_listener=1 || echo vnc_listener=0; "
            "test -f /home/hermes/.hermes/.homelab-installed && echo agent=1 || echo agent=0; "
            "if su -s /bin/bash hermes -c '/home/hermes/.local/bin/hermes computer-use screen status --json' "
            "2>/dev/null | grep -q '\"installed\": true'; then echo screen=1; else echo screen=0; fi"
        )
        rc, out, _ = sh(
            [
                "ssh",
                "-i",
                "/root/.ssh/homelab_hermes_ed25519",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                f"UserKnownHostsFile={HERMES_HOST_KEY_FILE}",
                "-o",
                "HostKeyAlgorithms=ssh-ed25519",
                "-o",
                "LogLevel=ERROR",
                f"root@{catalog_guest_ip('hermes')}",
                remote,
            ]
        )
        vals = {}
        if rc == 0:
            for line in out.splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    vals[key] = value
        result["hermes_ssh_service"] = "pass" if vals.get("ssh") == "active" else "fail"
        result["hermes_vnc_service"] = "pass" if vals.get("vnc") == "active" else "fail"
        result["hermes_ssh_listener"] = (
            "pass" if vals.get("ssh_listener") == "1" else "fail"
        )
        result["hermes_vnc_listener"] = (
            "pass" if vals.get("vnc_listener") == "1" else "fail"
        )
        result["hermes_agent_installed"] = (
            "pass" if vals.get("agent") == "1" else "fail"
        )
        result["hermes_screen_ready"] = "pass" if vals.get("screen") == "1" else "fail"

    print(json.dumps(result, indent=2))
    return 0 if all(v == "pass" for v in result.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
