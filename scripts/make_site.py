#!/usr/bin/env python3
"""Create deployable site images from a built base image and a rendered seed.

Examples:
  # One-USB site ISO/IMG with the seed embedded (treat the image as a secret!)
  python3 scripts/make_site.py --mode real --base-version 202612211627 \
      --out-prefix out/deploy/atlas

  # Safer two-USB flow: base ISO + a 16 MiB FAT image labelled SEED_DATA
  python3 scripts/make_site.py --mode real --base-version 202612211627 \
      --out-prefix out/deploy/atlas --separate-seed

The base image itself is never modified; outputs are written under out/deploy/.
"""

import argparse
import hashlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import inject_seed

TOOLS = Path.home() / ".local/tools/usr/bin"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def make_seed_usb(seed_tar: Path, out_img: Path, size_mb: int = 16):
    """Create a FAT filesystem image labelled SEED_DATA containing un-tarred seed files."""
    mformat = shutil.which("mformat") or str(TOOLS / "mformat")
    mcopy = shutil.which("mcopy") or str(TOOLS / "mcopy")
    out_img.parent.mkdir(parents=True, exist_ok=True)
    with open(out_img, "wb") as f:
        f.truncate(size_mb * 1024 * 1024)
    subprocess.run([mformat, "-i", str(out_img), "-v", "SEED_DATA", "::"], check=True)
    with tempfile.TemporaryDirectory() as td:
        with tarfile.open(seed_tar) as t:
            t.extractall(td, filter="data")
        for entry in sorted(Path(td).iterdir()):
            if entry.is_file():
                subprocess.run(
                    [mcopy, "-i", str(out_img), str(entry), "::/"], check=True
                )

    # Quick verification: list files and check the volume label.
    mdir = shutil.which("mdir") or str(TOOLS / "mdir")
    listing = subprocess.run(
        [mdir, "-i", str(out_img), "::/"], capture_output=True, text=True, check=True
    ).stdout
    if "SEED_DATA" not in listing and "seed_data" not in listing.lower():
        # mdir may not print the label depending on mtools version; verify with mlabel.
        mlabel = shutil.which("mlabel") or str(TOOLS / "mlabel")
        label = subprocess.run(
            [mlabel, "-s", "-i", str(out_img), "::"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        if "seed_data" not in label.lower():
            raise RuntimeError(f"SEED_DATA label missing from {out_img}: {label!r}")
    return out_img


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--mode", choices=["base", "test-wired", "test-wifi", "real"], default="real"
    )
    ap.add_argument(
        "--base-version",
        help="version suffix of out/images/incusos-wifi-<ver>.{iso,img}",
    )
    ap.add_argument("--base-iso", help="explicit base ISO path")
    ap.add_argument("--base-img", help="explicit base raw image path")
    ap.add_argument(
        "--seed", help="existing seed tar (otherwise render with make_seed.py)"
    )
    ap.add_argument("--allow-placeholder", action="store_true")
    ap.add_argument(
        "--out-prefix", required=True, help="output path prefix, e.g. out/deploy/atlas"
    )
    ap.add_argument(
        "--separate-seed",
        action="store_true",
        help="do not embed seed; also build SEED_DATA FAT image",
    )
    ap.add_argument("--skip-iso", action="store_true")
    ap.add_argument("--skip-img", action="store_true")
    args = ap.parse_args()

    prefix = (
        (ROOT / args.out_prefix).resolve()
        if not Path(args.out_prefix).is_absolute()
        else Path(args.out_prefix)
    )
    prefix.parent.mkdir(parents=True, exist_ok=True)
    seeds_dir = ROOT / "out" / "seeds"
    seeds_dir.mkdir(parents=True, exist_ok=True)

    if args.seed:
        seed_tar = Path(args.seed).resolve()
    else:
        seed_tar = seeds_dir / f"{args.mode}.tar"
        cmd = [
            sys.executable,
            str(ROOT / "scripts" / "make_seed.py"),
            "--mode",
            args.mode,
            "--out",
            str(seed_tar),
        ]
        if args.allow_placeholder:
            cmd.append("--allow-placeholder")
        subprocess.run(cmd, check=True)

    images = ROOT / "out" / "images"
    base_iso = Path(args.base_iso).resolve() if args.base_iso else None
    base_img = Path(args.base_img).resolve() if args.base_img else None
    if args.base_version:
        base_iso = base_iso or images / f"incusos-wifi-{args.base_version}.iso"
        base_img = base_img or images / f"incusos-wifi-{args.base_version}.img"
    if not base_iso or not base_iso.exists():
        if not base_iso:
            ap.error("--base-version or --base-iso is required")
        raise SystemExit(f"base ISO not found: {base_iso}")

    outputs = []
    if not args.skip_iso:
        iso_out = prefix.with_suffix(".iso")
        shutil.copy2(base_iso, iso_out)
        if not args.separate_seed:
            inject_seed.inject(iso_out, seed_tar, 2048)
            iso_out.chmod(0o600)
        outputs.append(iso_out)

    if not args.skip_img:
        if base_img is None or not base_img.exists():
            raise SystemExit(f"base raw image not found: {base_img}")
        img_out = prefix.with_suffix(".img")
        shutil.copy2(base_img, img_out)
        if not args.separate_seed:
            inject_seed.inject(img_out, seed_tar, 512)
            img_out.chmod(0o600)
        outputs.append(img_out)

    if args.separate_seed:
        seed_usb = Path(str(prefix) + "-seed.img")
        make_seed_usb(seed_tar, seed_usb)
        seed_usb.chmod(0o600)
        outputs.append(seed_usb)

    # Keep the rendered seed only when it is supposed to be secret-bearing; base mode seeds are portable.
    if args.mode != "base":
        seed_copy = Path(str(prefix) + ".seed.tar")
        shutil.copy2(seed_tar, seed_copy)
        seed_copy.chmod(0o600)
        outputs.append(seed_copy)

    sums = Path(str(prefix) + ".sha256")
    with open(sums, "w") as f:
        f.writelines(f"{sha256(p)}  {p.name}\n" for p in outputs)
    outputs.append(sums)

    print("wrote:")
    for p in outputs:
        print(f"  {p} ({p.stat().st_size / 1048576:.1f} MiB)")
    if not args.separate_seed and args.mode != "base":
        print(
            "WARNING: this image embeds plaintext Wi-Fi/Tailscale credentials in the seed partition."
        )
        print(
            "         Treat it as a secret; first boot scrubs the target seed partition after applying."
        )
        print("         Use --separate-seed for the safer two-USB flow.")


if __name__ == "__main__":
    main()
