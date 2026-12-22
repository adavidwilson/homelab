#!/usr/bin/env python3
"""Add real Tailscale services and the real_tailnet_test probe to a deployed target.

Reads the installed target's seed-data tar stream, replaces `probe.yaml` (no
test-only `_tailscale0` veth; real tailnet checks on) and adds `services.yaml`
with the single-use host auth key, then writes the tar back into the target's
seed-data partition.  Requires a deployed target produced by
`scripts/test_bootstrap_e2e.py`; the target must be powered off.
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

PROBE = (
    "poweroff: false\n"
    "reboot_once: false\n"
    "guest_test: false\n"
    "wifi_test: true\n"
    "ap_outage: false\n"
    "real_tailnet_test: true\n"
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
        "--out-seed",
        default=None,
        help="optional path to keep a copy of the rewritten seed tar (contains secrets)",
    )
    args = ap.parse_args()

    target = Path(args.target).resolve()
    services = make_seed.services_yaml("test-tailnet")
    if not services:
        raise SystemExit("failed to render test-tailnet services.yaml")
    members = read_seed_members(target)
    out = io.BytesIO()
    names = set()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for member, data in members:
            names.add(member.name)
            if member.name == "probe.yaml":
                data = PROBE.encode()
                member.size = len(data)
            tf.addfile(member, io.BytesIO(data))
        if "services.yaml" not in names:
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
        f"patched {target.name}: probe.yaml + services.yaml "
        f"({len(seed_bytes)} bytes at seed offset {offset})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
