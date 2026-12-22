#!/usr/bin/env python3
"""Bake signed application sysext images into the seed-data partition.

The seed-data partition is enlarged to 2 GiB in the custom image. The first
16 MiB is reserved for the normal seed tar (injected by make_site.py). At
offset 16 MiB we store a length-prefixed JSON header, and from offset 64 MiB
the raw application sysext images are stored back to back:

    incus.raw
    gpu-support.raw (optional)

incus-osd reads the header and artifacts from /dev/disk/by-partlabel/seed-data
on first boot, so the primary application (and the GPU support extension) is
available without an external update server. No bootstrap logic or secrets are
stored here.
"""

import argparse
import hashlib
import json
import os
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import gpt

HEADER_OFFSET = 16 * 1024 * 1024
BLOB_START = 64 * 1024 * 1024
ALIGN = 4096


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def align_up(value, align=ALIGN):
    return (value + align - 1) // align * align


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--incus", required=True, help="path to incus.raw")
    ap.add_argument(
        "--gpu-support", help="path to gpu-support.raw (optional, baked if given)"
    )
    ap.add_argument(
        "--artifact",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="additional named artifact to bake (repeatable)",
    )
    args = ap.parse_args()

    artifacts = [("incus.raw", Path(args.incus))]
    if args.gpu_support:
        artifacts.append(("gpu-support.raw", Path(args.gpu_support)))
    for spec in args.artifact:
        if "=" not in spec:
            raise SystemExit(f"invalid --artifact {spec!r}; expected NAME=PATH")
        name, path = spec.split("=", 1)
        if not name.endswith(".raw"):
            raise SystemExit(f"artifact name must end in .raw: {name!r}")
        artifacts.append((name, Path(path)))

    image = Path(args.image)
    for name, src in artifacts:
        if not src.exists():
            raise SystemExit(f"missing baked artifact {name}: {src}")

    g = gpt.GPT(image, 512)
    part = g.find("seed-data")
    if part is None:
        raise SystemExit("no seed-data partition in image")
    part_offset, part_size = g.partition_bytes(part)

    header = {"version": 1, "files": {}}
    offset = BLOB_START
    for name, src in artifacts:
        size = src.stat().st_size
        if offset + size > part_size:
            raise SystemExit(
                f"seed-data partition too small for baked {name} "
                f"({offset + size} > {part_size} bytes)"
            )
        header["files"][name] = {
            "offset": offset,
            "size": size,
            "sha256": sha256_file(src),
        }
        offset = align_up(offset + size)

    header_bytes = json.dumps(header, separators=(",", ":")).encode()
    prefix = struct.pack("<I", len(header_bytes))

    with open(image, "r+b") as img:
        img.seek(part_offset + HEADER_OFFSET)
        img.write(prefix + header_bytes)
        for name, src in artifacts:
            meta = header["files"][name]
            img.seek(part_offset + meta["offset"])
            remaining = meta["size"]
            with open(src, "rb") as f:
                while remaining:
                    chunk = f.read(min(8 * 1024 * 1024, remaining))
                    if not chunk:
                        raise SystemExit(f"short read from {src}")
                    img.write(chunk)
                    remaining -= len(chunk)
        img.flush()
        os.fsync(img.fileno())

    for name, meta in header["files"].items():
        print(
            f"baked {name} into seed-data partition at offset {meta['offset']} "
            f"({meta['size']} bytes, sha256 {meta['sha256'][:16]}...)"
        )


if __name__ == "__main__":
    main()
