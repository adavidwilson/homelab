#!/usr/bin/env python3
"""Write a seed tar archive into the seed-data partition of a raw or ISO IncusOS image."""

import sys
from pathlib import Path

from gpt import GPT


def inject(image: Path, seed_tar: Path, sector_size: int = 512):
    image = Path(image)
    seed = Path(seed_tar).read_bytes()
    gpt = GPT(image, sector_size)
    part = gpt.find("seed-data")
    offset, size = gpt.partition_bytes(part)
    if len(seed) > size:
        raise SystemExit(
            f"seed archive ({len(seed)} bytes) is larger than the seed-data partition ({size} bytes)"
        )

    with open(image, "r+b") as f:
        f.seek(offset)
        f.write(seed)
        if len(seed) < size:
            f.write(b"\x00" * min(size - len(seed), 4096))

    print(
        f"injected {len(seed)} bytes into {image.name} seed-data at offset {offset} (sector_size={sector_size})"
    )


def read_seed(image: Path, sector_size: int = 512):
    gpt = GPT(image, sector_size)
    part = gpt.find("seed-data")
    offset, size = gpt.partition_bytes(part)
    with open(image, "rb") as f:
        f.seek(offset)
        data = f.read(size)
    return data.rstrip(b"\x00")


def main():
    if len(sys.argv) < 4:
        print("usage: inject_seed.py <image> <seed.tar> [sector_size]", file=sys.stderr)
        sys.exit(2)
    inject(
        Path(sys.argv[1]),
        Path(sys.argv[2]),
        int(sys.argv[3]) if len(sys.argv) > 3 else 512,
    )


if __name__ == "__main__":
    main()
