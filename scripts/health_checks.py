#!/usr/bin/env python3
"""Lightweight deployment health checks executed inside the management guest.

Prints a JSON object mapping check name to pass/fail. No secrets are read.
"""

import json
import subprocess
import sys


def sh(cmd, timeout=60):
    p = subprocess.run(
        cmd, check=False, text=True, capture_output=True, timeout=timeout
    )
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def main():
    result = {}

    rc, out, _ = sh(["incus", "list", "--format", "csv", "-c", "ns"])
    result["incus_api"] = "pass" if rc == 0 else "fail"
    lines = [l.split(",") for l in out.splitlines() if l]
    states = {row[0]: row[1] for row in lines if len(row) >= 2}

    for name in ("mgmt", "update-server", "caddy", "test-app"):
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
        result["caddy_plain_http_absent"] = (
            "pass" if rc == 0 and ":80 " not in out else "fail"
        )

    print(json.dumps(result, indent=2))
    return 0 if all(v == "pass" for v in result.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
