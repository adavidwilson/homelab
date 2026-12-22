#!/usr/bin/env python3
"""Publish a locally built IncusOS image to a custom update mirror.

Runs upstream's generate-manifests + image-publisher sync with our personal
update CA (signing certificate update-E1, chain root-E1) inside the build tree,
producing a mirror directory that can be served over HTTP(S) as the provider
`server_url`.

Usage:
  python3 scripts/publish_update.py --version 202612211627 \
      --mirror out/update-mirror [--src out/src/incus-os] [--channel custom]
"""

import argparse
import gzip
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def gz_bytes(path: Path) -> bytes:
    with open(path, "rb") as f:
        raw = f.read()
    # Deterministic gzip: no filename, mtime 0.
    return gzip.compress(raw, compresslevel=1, mtime=0)


def add_to_zip(zf: zipfile.ZipFile, name: str, data: bytes):
    info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_STORED
    zf.writestr(info, data)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument("--mirror", default=str(ROOT / "out" / "update-mirror"))
    ap.add_argument("--src", default=str(ROOT / "out" / "src" / "incus-os"))
    ap.add_argument("--channel", default="custom")
    ap.add_argument("--origin", default="incusos-wifi-appliance")
    ap.add_argument(
        "--no-os",
        action="store_true",
        help="publish only application artifacts (fast test)",
    )
    args = ap.parse_args()

    src = Path(args.src).resolve()
    out = src / "mkosi.output"
    mirror = Path(args.mirror).resolve()
    mirror.mkdir(parents=True, exist_ok=True)
    tools = Path.home() / ".local" / "tools" / "usr" / "bin"
    env = dict(os.environ)
    env["PATH"] = ":".join(
        [
            str(Path.home() / ".local/bin"),
            str(Path.home() / ".local/go/bin"),
            str(tools),
            env.get("PATH", ""),
        ]
    )

    if not (src / "incus-osd" / "image-publisher").exists():
        raise SystemExit(
            f"build tree {src} lacks incus-osd/image-publisher; run scripts/build.sh first"
        )
    if not (out / f"IncusOS_{args.version}.manifest.json").exists():
        # Generate IncusOS manifests (requires upstream generate-manifests binary).
        (src / "upload").mkdir(exist_ok=True)
        subprocess.run(
            [str(src / "incus-osd" / "generate-manifests"), "."],
            cwd=src,
            env=env,
            check=True,
        )
        upload = src / "upload"
        for p in upload.glob("*.json"):
            shutil.move(str(p), str(out / p.name))
        shutil.rmtree(upload, ignore_errors=True)

    needed = [
        out / f"IncusOS_{args.version}.manifest.json",
        out / "incus.manifest.json",
        out / "incus.raw",
    ]
    for p in needed:
        if not p.exists():
            raise SystemExit(f"missing build artifact: {p}")

    stage = Path(tempfile.mkdtemp(prefix="incusos-publish-"))
    zip_path = stage / f"image-{args.version}-amd64.zip"
    try:
        with zipfile.ZipFile(zip_path, "w", allowZip64=True) as zf:
            for name in [
                f"IncusOS_{args.version}.manifest.json",
                "incus.manifest.json",
                "debug.manifest.json",
                "gpu-support.manifest.json",
            ]:
                p = out / name
                if p.exists():
                    add_to_zip(zf, name + ".gz", gz_bytes(p))
            for name in ["incus.raw", "debug.raw", "gpu-support.raw"]:
                p = out / name
                if p.exists():
                    add_to_zip(zf, name + ".gz", gz_bytes(p))
            if not args.no_os:
                for srcname, zname in [
                    (f"IncusOS_{args.version}.efi", f"IncusOS_{args.version}.efi.gz"),
                    (f"IncusOS_{args.version}.raw", f"IncusOS_{args.version}.img.gz"),
                ]:
                    p = out / srcname
                    if not p.exists():
                        raise SystemExit(f"missing OS artifact: {p}")
                    add_to_zip(zf, zname, gz_bytes(p))
                for p in sorted(out.glob(f"IncusOS_{args.version}.usr-*.raw")):
                    add_to_zip(zf, p.name + ".gz", gz_bytes(p))

        keys_src = src
        pub_env = dict(env)
        pub_env.update(
            {
                "SIG_KEY": str(keys_src / "certs" / "cas" / "update-E1.key"),
                "SIG_CERTIFICATE": str(
                    keys_src / "incus-osd" / "certs" / "files" / "update-E1.crt"
                ),
                "SIG_CHAIN": str(
                    keys_src / "incus-osd" / "certs" / "files" / "root-E1.crt"
                ),
                "UPDATE_CHANNEL": args.channel,
                "UPDATE_ORIGIN": args.origin,
            }
        )
        subprocess.run(
            [
                str(src / "incus-osd" / "image-publisher"),
                "sync",
                str(mirror),
                str(zip_path),
            ],
            env=pub_env,
            check=True,
        )
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    print(f"published {args.version} (channel {args.channel}) to {mirror}")
    print(
        f"serve as provider server_url = http://<host>:<port>/... where index.sjson is at {mirror}/index.sjson"
    )
    for p in sorted(mirror.iterdir()):
        print("  ", p.name)


if __name__ == "__main__":
    main()
