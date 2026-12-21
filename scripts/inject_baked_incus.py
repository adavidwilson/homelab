#!/usr/bin/env python3
"""Bake the signed Incus application sysext into the seed-data partition.

The seed-data partition is enlarged to 2 GiB in the custom image. The first
16 MiB is reserved for the normal seed tar (injected by make_site.py). At
offset 16 MiB we store a length-prefixed JSON header, and at offset 64 MiB the
raw Incus application sysext:

    incus.raw

incus-osd reads the header and artifact from /dev/disk/by-partlabel/seed-data
on first boot, so the Incus application is available without an external update
server. No bootstrap logic or secrets are stored here.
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


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--incus", required=True)
    args = ap.parse_args()

    image = Path(args.image)
    src = Path(args.incus)
    if not src.exists():
        raise SystemExit(f"missing baked artifact: {src}")

    g = gpt.GPT(image, 512)
    part = g.find("seed-data")
    if part is None:
        raise SystemExit("no seed-data partition in image")
    part_offset, part_size = g.partition_bytes(part)

    size = src.stat().st_size
    if BLOB_START + size > part_size:
        raise SystemExit("seed-data partition too small for baked incus.raw")

    meta = {
        "offset": BLOB_START,
        "size": size,
        "sha256": sha256_file(src),
    }
    header = {"version": 1, "files": {"incus.raw": meta}}
    header_bytes = json.dumps(header, separators=(",", ":")).encode()
    prefix = struct.pack("<I", len(header_bytes))

    with open(image, "r+b") as img:
        img.seek(part_offset + HEADER_OFFSET)
        img.write(prefix + header_bytes)
        img.seek(part_offset + BLOB_START)
        remaining = size
        with open(src, "rb") as f:
            while remaining:
                chunk = f.read(min(8 * 1024 * 1024, remaining))
                if not chunk:
                    raise SystemExit(f"short read from {src}")
                img.write(chunk)
                remaining -= len(chunk)
        img.flush()
        os.fsync(img.fileno())

    print(
        f"baked incus.raw into seed-data partition at offset {BLOB_START} "
        f"({size} bytes, sha256 {meta['sha256'][:16]}...)"
    )


if __name__ == "__main__":
    main()
