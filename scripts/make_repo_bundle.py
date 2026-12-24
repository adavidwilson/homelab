#!/usr/bin/env python3
"""Create a deterministic operator-side snapshot of the service repository.

This bundle is transferred to the management guest by the operator bootstrap.
It deliberately excludes secrets, keys, build outputs and Git metadata.
"""

import argparse
import gzip
import io
import os
import tarfile
from pathlib import Path

INCLUDE = [
    ".gitignore",
    "README.md",
    "mise.toml",
    "LICENSE",
    "LICENSES",
    "NOTICE",
    "versions.lock",
    "upstream.lock",
    "site.env.example",
    "config",
    "tofu",
    "ansible",
    "applications",
    "scripts",
    "mgmt",
    "bootstrap",
    "docs",
    "patches",
]

EXCLUDE_DIRS = {
    "secrets",
    "keys",
    "out",
    ".git",
    "__pycache__",
    ".terraform",
    ".ansible",
}


def excluded(rel: Path) -> bool:
    if any(p in EXCLUDE_DIRS for p in rel.parts):
        return True
    if rel.name in ("site.env", ".terraform.lock.hcl"):
        return True
    if rel.name == ".gitignore":
        return False
    return (
        rel.name.endswith((".pyc", ".iso", ".img", ".qcow2", ".raw", ".tfstate"))
        or ".tfstate." in rel.name
        or rel.name.endswith(".tfplan")
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    root = Path(args.root).resolve()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    entries = []
    for item in INCLUDE:
        p = root / item
        if not p.exists():
            continue
        if p.is_file():
            entries.append(p)
            continue
        for dirpath, dirnames, filenames in os.walk(p):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDE_DIRS)
            for fn in sorted(filenames):
                fp = Path(dirpath) / fn
                rel = fp.relative_to(root)
                if excluded(rel):
                    continue
                entries.append(fp)
    entries.sort(key=lambda p: str(p.relative_to(root)))

    tmp = out.with_suffix(out.suffix + ".tmp")
    with (
        open(tmp, "wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar,
    ):
        for fp in entries:
            data = fp.read_bytes()
            rel = str(fp.relative_to(root))
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            mode = fp.stat().st_mode & 0o777
            info.mode = 0o755 if (mode & 0o111) else 0o644
            tar.addfile(info, io.BytesIO(data))
    os.chmod(tmp, 0o600)
    tmp.replace(out)
    print(f"wrote {out} ({out.stat().st_size} bytes, {len(entries)} files)")


if __name__ == "__main__":
    main()
