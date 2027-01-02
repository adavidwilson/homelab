#!/usr/bin/env python3
"""Extract the torq binary from an OCI image layout written by skopeo."""

from __future__ import annotations

import json
import sys
import tarfile
from pathlib import Path


def _blob_path(layout: Path, digest: str) -> Path:
    algorithm, _, value = digest.partition(":")
    if not algorithm or not value or "/" in value or ".." in value:
        raise ValueError(f"unsupported digest: {digest!r}")
    return layout / "blobs" / algorithm / value


def _read_descriptor(layout: Path, descriptor: dict) -> dict:
    return json.loads(_blob_path(layout, descriptor["digest"]).read_text())


def extract(image: Path, output: Path) -> int:
    index = json.loads((image / "index.json").read_text())
    manifests = index.get("manifests") or []
    if not manifests:
        print("OCI image index has no manifests", file=sys.stderr)
        return 1
    manifest = _read_descriptor(image, manifests[0])
    while "layers" not in manifest and manifest.get("manifests"):
        manifest = _read_descriptor(image, manifest["manifests"][0])
    for layer in manifest.get("layers") or []:
        blob = _blob_path(image, layer["digest"])
        with tarfile.open(blob, "r:*") as archive:
            try:
                member = archive.getmember("torq")
            except KeyError:
                continue
            if not member.isfile():
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            output.write_bytes(handle.read())
            return 0
    print("torq binary not found in image layers", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: extract_torq.py <oci-layout> <output>", file=sys.stderr)
        return 2
    return extract(Path(argv[1]), Path(argv[2]))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
