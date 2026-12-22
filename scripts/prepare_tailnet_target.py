#!/usr/bin/env python3
"""Patch the installed target's seed-data for real-tailnet testing.

Reads the installed target's seed-data tar stream and replaces `probe.yaml`.
With `--probe-mode api` it enables the test-only simulated `_tailscale0` veth
so the builder can reach the host API through the QEMU hostfwd port; with
`--probe-mode real` (the default) it enables the real-tailnet probe checks on
a boot without the simulated veth.

By default it also adds `services.yaml` with the reusable operator Tailscale
auth key (for a fresh install where the services seed is still applied on
first boot).  Pass `--drop-services` when patching an already-bootstrapped
target: IncusOS only applies `services.yaml` once (`ServicesSeedApplied`), so
Tailscale must be configured through the IncusOS REST API instead (see
`scripts/test_tailnet_live.py`, which does this from the mgmt guest).

Requires a deployed target produced by `scripts/test_bootstrap_e2e.py`; the
target must be powered off.
"""

import argparse
import io
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import make_seed
from gpt import GPT

PROBE_REAL = (
    "poweroff: false\n"
    "reboot_once: false\n"
    "guest_test: false\n"
    "wifi_test: true\n"
    "ap_outage: false\n"
    "real_tailnet_test: true\n"
)

PROBE_API = (
    "poweroff: false\n"
    "reboot_once: false\n"
    "guest_test: false\n"
    "wifi_test: true\n"
    "ap_outage: false\n"
    "tailnet_test: true\n"
)


def read_seed_members(target: Path) -> list[tuple[tarfile.TarInfo, bytes]]:
    gpt = GPT(target, 512)
    part = gpt.find("seed-data")
    offset, _size = gpt.partition_bytes(part)
    members = []
    with open(target, "rb") as fh:
        fh.seek(offset)
        with tarfile.open(fileobj=fh, mode="r|") as tf:
            for member in tf:
                data = tf.extractfile(member).read() if member.isfile() else b""
                members.append((member, data))
    return members


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", required=True)
    ap.add_argument(
        "--probe-mode",
        choices=("real", "api"),
        default="real",
        help="api enables the simulated _tailscale0 hostfwd veth; real enables real_tailnet_test",
    )
    ap.add_argument(
        "--drop-services",
        action="store_true",
        help="remove services.yaml instead of adding it (already-bootstrapped target)",
    )
    ap.add_argument(
        "--out-seed",
        default=None,
        help="optional path to keep a copy of the rewritten seed tar (contains secrets)",
    )
    args = ap.parse_args()

    target = Path(args.target).resolve()
    probe = PROBE_API if args.probe_mode == "api" else PROBE_REAL
    services = None
    if not args.drop_services:
        services = make_seed.services_yaml("test-tailnet")
        if not services:
            raise SystemExit("failed to render test-tailnet services.yaml")
    members = read_seed_members(target)
    out = io.BytesIO()
    names = set()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for member, data in members:
            names.add(member.name)
            if args.drop_services and member.name == "services.yaml":
                continue
            if member.name == "probe.yaml":
                data = probe.encode()
                member.size = len(data)
            elif member.name == "services.yaml" and services is not None:
                data = services.encode()
                member.size = len(data)
                member.mode = 0o600
            tf.addfile(member, io.BytesIO(data))
        if services is not None and "services.yaml" not in names:
            data = services.encode()
            info = tarfile.TarInfo("services.yaml")
            info.size = len(data)
            info.mode = 0o600
            tf.addfile(info, io.BytesIO(data))

    seed_bytes = out.getvalue()
    gpt = GPT(target, 512)
    part = gpt.find("seed-data")
    offset, size = gpt.partition_bytes(part)
    if len(seed_bytes) > size:
        raise SystemExit("new seed tar larger than seed-data partition")
    with open(target, "r+b") as fh:
        fh.seek(offset)
        fh.write(seed_bytes)
        fh.write(b"\x00" * min(size - len(seed_bytes), 4096))
    if args.out_seed:
        Path(args.out_seed).write_bytes(seed_bytes)
    print(
        f"patched {target.name}: probe={args.probe_mode} "
        f"services={'dropped' if args.drop_services else 'written'} "
        f"({len(seed_bytes)} bytes at seed offset {offset})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
