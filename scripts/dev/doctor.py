#!/usr/bin/env python3
"""Report capability matrix and exact host prerequisite remediation."""

from __future__ import annotations

import argparse
import json
import os
import sys

from builder import load_state
from capabilities import (
    Check,
    ProbeReport,
    podman_usable,
    print_report,
    probe_builder_host,
    probe_builder_vm,
    probe_local_client,
    reports_to_data,
)
from common import ROOT, detect_package_manager, install_command, packages_for
from secrets_check import Checker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check local client, container runtime, builder host and builder VM capabilities"
    )
    parser.add_argument(
        "--host",
        default=None,
        help="builder host target (local or SSH destination; default: $HOMELAB_BUILDER_HOST, state host, or local)",
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero if any non-optional check fails",
    )
    parser.add_argument("--cpus", type=int, default=8)
    parser.add_argument("--memory-gb", type=int, default=24)
    parser.add_argument("--disk-gb", type=int, default=200)
    args = parser.parse_args(argv)

    try:
        state = load_state()
    except Exception as exc:  # noqa: BLE001
        print(f"WARN: builder state unreadable: {exc}", file=sys.stderr)
        state = None

    host_target = (
        args.host
        or os.environ.get("HOMELAB_BUILDER_HOST")
        or (state.get("host") if state else None)
        or "local"
    )
    resources = {
        "cpus": args.cpus,
        "memory_gb": args.memory_gb,
        "disk_gb": args.disk_gb,
    }
    if state and state.get("resources") and not args.host:
        res = state["resources"]
        resources = {
            "cpus": int(res.get("cpus", args.cpus)),
            "memory_gb": int(res.get("memory_gb", args.memory_gb)),
            "disk_gb": int(res.get("disk_gb", args.disk_gb)),
        }

    client = probe_local_client()
    host = probe_builder_host(
        host_target,
        cpus=resources["cpus"],
        memory_gb=resources["memory_gb"],
        disk_gb=resources["disk_gb"],
    )
    if state:
        vm = probe_builder_vm(state)
    else:
        vm = ProbeReport("Builder VM")
        vm.checks.append(
            Check(
                "builder VM",
                False,
                "no builder registered on this client",
                "bin/mise run builder:create --host "
                + ("<user@kvm-host>" if host_target == "local" else host_target),
                optional=True,
            )
        )

    secrets_report = ProbeReport("Secrets")
    secret_results = Checker(ROOT).run()
    failed_secrets = [r for r in secret_results if not r.ok and not r.optional]
    secrets_report.checks.append(
        Check(
            "secrets/keys/site.env",
            not failed_secrets,
            "complete"
            if not failed_secrets
            else f"{len(failed_secrets)} item(s) missing/invalid (expected on a fresh clone)",
            ""
            if not failed_secrets
            else "run `bin/mise run secrets:check` for exact missing files/fixes",
            optional=True,
        )
    )

    reports = [client, host, vm, secrets_report]
    podman_ok = podman_usable()
    client_ok = all(
        check.ok
        for check in client.checks
        if check.name in ("python3", "ssh client + ssh-keygen", "tar")
    )
    vm_ready = bool(state) and vm.ok
    light_available = podman_ok or vm_ready
    heavy_available = vm_ready
    operator_available = podman_ok

    summary = {
        "client_ok": client_ok,
        "podman_rootless": podman_ok,
        "builder_host_target": host_target,
        "builder_host_ready": host.ok,
        "builder_vm_ready": vm_ready,
        "light_tier_available": light_available,
        "heavy_tier_available": heavy_available,
        "operator_tier_available": operator_available,
        "secrets_complete": not failed_secrets,
        "resources": resources,
    }

    if args.json:
        print(
            json.dumps(
                {"reports": reports_to_data(reports), "summary": summary}, indent=2
            )
        )
    else:
        for report in reports:
            print_report(report)
            print()
        print("== Capabilities")
        light_via = (
            "builder VM"
            if vm_ready
            else ("rootless container" if podman_ok else "unavailable")
        )
        print(f"  light tier (lint/format/test/setup/secrets): {light_via}")
        print(
            "  heavy tier (build/dist/e2e): "
            + ("builder VM" if heavy_available else "unavailable")
        )
        print(
            "  operator tier (bootstrap/status/logs/snapshot/rollback): "
            + (
                "rootless container + mounted credentials"
                if operator_available
                else "unavailable"
            )
        )
        print()
        if host_target != "local":
            print(
                "Builder host account setup/audit: "
                f"`bin/mise run builder:host:setup -- --host {host_target}`"
            )
        if not vm_ready and host.ok:
            print(
                f"Next step: create the builder with `bin/mise run builder:create --host {host_target}`"
            )
        elif not podman_ok and host_target != "local":
            print(
                f"To run light tasks locally, install rootless Podman: "
                f"{install_command(detect_package_manager(), packages_for(detect_package_manager())['podman'])}"
            )
        if not secrets_report.checks[0].ok:
            print(
                "Secrets are incomplete (fresh clone is expected): run `bin/mise run secrets:check`."
            )
        if not light_available and not host.ok:
            pm = detect_package_manager()
            print(
                "No execution path yet. Either:\n"
                f"  1) point at a KVM host: bin/mise run doctor --host <user@kvm-host>; or\n"
                f"  2) install the light container runtime: "
                f"{install_command(pm, packages_for(pm)['podman'])}"
            )

    if args.strict:
        all_ok = client.ok and host.ok and vm.ok and podman_ok
        return 0 if all_ok else 1
    return 0 if (light_available or host.ok) else 1


if __name__ == "__main__":
    sys.exit(main())
