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
import json
import os
import re
import shutil
import subprocess
import tarfile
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


USR_ARTIFACT_PATTERNS = {
    "usr image": re.compile(r"\.usr-(x86-64|arm64)\.[0-9a-f]+\.raw$"),
    "usr verity": re.compile(r"\.usr-(x86-64|arm64)-verity\.[0-9a-f]+\.raw$"),
    "usr verity signature": re.compile(
        r"\.usr-(x86-64|arm64)-verity-sig\.[0-9a-f]+\.raw$"
    ),
}
TEST_ONLY_PACKAGES = {"hostapd"}
RELEASE_RE = re.compile(r"^\d{12}$")


def validate_release_artifacts(out: Path, version: str) -> None:
    """Refuse a version whose build artifacts are mixed or contain test-only parts."""
    usr_files = sorted(out.glob(f"IncusOS_{version}.usr-*.raw"))
    for label, pattern in USR_ARTIFACT_PATTERNS.items():
        matches = [p for p in usr_files if pattern.search(p.name)]
        if len(matches) != 1:
            raise SystemExit(
                f"expected exactly one {label} for {version}, found {len(matches)}: "
                + ", ".join(p.name for p in matches)
            )

    manifest = out / f"IncusOS_{version}.manifest.json"
    if manifest.exists():
        packages = json.loads(manifest.read_text()).get("packages", [])
        names = {p.get("name") for p in packages if isinstance(p, dict)}
        bad = sorted(names & TEST_ONLY_PACKAGES)
        if bad:
            raise SystemExit(
                f"refusing to publish {version}: manifest contains test-only packages "
                + ", ".join(bad)
                + " (test and production builds probably shared a version)"
            )


def prune_mirror(mirror: Path, keep: int) -> None:
    """Keep the newest keep-1 existing releases; the new release is added next."""
    if keep < 1:
        raise SystemExit("--keep must be at least 1")
    releases = sorted(
        (p for p in mirror.iterdir() if p.is_dir() and RELEASE_RE.fullmatch(p.name)),
        key=lambda p: p.name,
        reverse=True,
    )
    for stale in releases[max(keep - 1, 0) :]:
        print(f"   pruning old release {stale.name}")
        shutil.rmtree(stale)


def ensure_release_absent(mirror: Path, version: str) -> None:
    """image-publisher skips an existing release directory without regenerating the index."""
    if (mirror / version).exists():
        raise SystemExit(
            f"mirror already contains {version}; move {mirror / version} aside "
            "and re-run (the publisher does not regenerate the index for an existing release)"
        )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument(
        "--keep",
        type=int,
        default=2,
        help="releases to keep in the mirror including the new one (default: 2)",
    )
    ap.add_argument("--mirror", default=str(ROOT / "out" / "update-mirror"))
    ap.add_argument("--src", default=str(ROOT / "out" / "src" / "incus-os"))
    ap.add_argument("--channel", default="custom")
    ap.add_argument("--origin", default="incusos-wifi-appliance")
    ap.add_argument(
        "--no-os",
        action="store_true",
        help="publish only application artifacts (fast test)",
    )
    ap.add_argument(
        "--secureboot-keys-dir",
        default=str(ROOT / "keys" / "incusos" / "certs" / "efi" / "updates"),
        help="directory with signed KEK_/db_/dbx_*.auth Secure Boot updates",
    )
    ap.add_argument(
        "--no-secureboot",
        action="store_true",
        help="do not publish SecureBootKeys_<version>.tar even if updates exist",
    )
    args = ap.parse_args()

    src = Path(args.src).resolve()
    out = src / "mkosi.output"
    mirror = Path(args.mirror).resolve()
    mirror.mkdir(parents=True, exist_ok=True)
    ensure_release_absent(mirror, args.version)
    prune_mirror(mirror, args.keep)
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

    validate_release_artifacts(out, args.version)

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

        secureboot_tar = None
        if not args.no_secureboot:
            sb_dir = Path(args.secureboot_keys_dir).resolve()
            auth_files = (
                sorted(p for p in sb_dir.glob("*.auth") if p.is_file())
                if sb_dir.is_dir()
                else []
            )
            if auth_files:
                bad = [
                    p.name
                    for p in auth_files
                    if not re.fullmatch(r"(KEK|db|dbx)_[0-9A-F]+\.auth", p.name)
                ]
                if bad:
                    raise SystemExit(
                        "invalid Secure Boot update filenames (expected "
                        "KEK_/db_/dbx_<SHA256>.auth at top level): " + ", ".join(bad)
                    )
                secureboot_tar = stage / f"SecureBootKeys_{args.version}.tar.gz"
                tar_path = stage / f"SecureBootKeys_{args.version}.tar"
                with tarfile.open(tar_path, "w", format=tarfile.USTAR_FORMAT) as tf:
                    for p in auth_files:
                        info = tf.gettarinfo(str(p), arcname=p.name)
                        info.uid = 0
                        info.gid = 0
                        info.uname = ""
                        info.gname = ""
                        info.mtime = 0
                        info.mode = 0o644
                        with open(p, "rb") as f:
                            tf.addfile(info, f)
                # The images provider streams every asset through gzip.NewReader,
                # so serve SecureBootKeys_<version>.tar.gz (decompressed on the
                # appliance to SecureBootKeys_<version>.tar).
                secureboot_tar.write_bytes(
                    gzip.compress(tar_path.read_bytes(), compresslevel=9, mtime=0)
                )
                tar_path.unlink()
                print(
                    "packaged Secure Boot key updates: "
                    + ", ".join(p.name for p in auth_files)
                )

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
        if secureboot_tar is not None:
            pub_env["UPDATE_SECUREBOOT"] = str(secureboot_tar)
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
