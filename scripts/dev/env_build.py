#!/usr/bin/env python3
"""Build the pinned light-tier rootless dev container image with Podman."""

from __future__ import annotations

import argparse
import shutil
import sys

from common import (
    CONTAINERFILE,
    ROOT,
    detect_package_manager,
    install_command,
    packages_for,
    run,
    toolchain_hash,
)


def image_tag() -> str:
    return f"localhost/homelab-dev:{toolchain_hash()[:12]}"


def image_exists() -> bool:
    if not shutil.which("podman"):
        return False
    proc = run(["podman", "image", "exists", image_tag()], timeout=30)
    return proc.returncode == 0


def build_image(*, no_cache: bool = False, quiet: bool = False) -> int:
    if not shutil.which("podman"):
        pm = detect_package_manager()
        print(
            "ERROR: rootless Podman is not installed.\n"
            f"Install: {install_command(pm, packages_for(pm)['podman'])}\n"
            "Then verify with `podman info` and retry.",
            file=sys.stderr,
        )
        return 1
    argv = [
        "podman",
        "build",
        "--format",
        "docker",
        "-f",
        str(CONTAINERFILE),
        "-t",
        image_tag(),
        "-t",
        "localhost/homelab-dev:latest",
    ]
    if no_cache:
        argv.append("--no-cache")
    argv.append(str(ROOT))
    print(f"== building {image_tag()} from env/dev/Containerfile")
    if quiet:
        proc = run(argv, capture=True)
        if proc.returncode != 0:
            sys.stderr.write((proc.stderr or b"").decode(errors="replace"))
    else:
        proc = run(argv, capture=False)
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the homelab dev container image"
    )
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    if args.quiet:
        return 1 if build_image(no_cache=args.no_cache, quiet=True) != 0 else 0
    return build_image(no_cache=args.no_cache)


if __name__ == "__main__":
    sys.exit(main())
