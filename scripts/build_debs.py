#!/usr/bin/env python3
"""Build the two small helper .debs IncusOS needs (initrd-utils, microcode-metapackage)
without debhelper/debuild, so the build works on a rootless builder."""

import glob
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def copy_file(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if src.suffix == ".sh" or src.name == "initrd-utils":
        dst.chmod(0o755)


def build_initrd_utils(src: Path, out: Path):
    pkg = src / "mkosi.packages" / "initrd-utils"
    root = Path(tempfile.mkdtemp(prefix="initrd-utils-deb-"))
    try:
        control = root / "DEBIAN"
        control.mkdir()
        (control / "control").write_text(
            "Package: initrd-utils\n"
            "Version: 0.1\n"
            "Architecture: amd64\n"
            "Maintainer: IncusOS WiFi Build <root@localhost>\n"
            "Replaces: base-files\n"
            "Depends: kpartx, lshw, multipath-tools, pciutils, usbutils, swtpm-tools, "
            "systemd-container, systemd-tpm\n"
            "Section: admin\n"
            "Priority: optional\n"
            "Description: initrd utilities for IncusOS\n"
            " Various utilities, services, and configuration files needed in the IncusOS initrd.\n"
        )

        # debian/initrd-utils.install maps "source target-dir/" lines.
        install_file = pkg / "debian" / "initrd-utils.install"
        for raw in install_file.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            sources, dest_dir = parts[0], parts[-1]
            dest = root / dest_dir.lstrip("/")
            for source in glob.glob(str(pkg / sources)):
                src_path = Path(source)
                dst_path = dest / src_path.name
                if src_path.is_dir():
                    shutil.copytree(src_path, dst_path, dirs_exist_ok=True)
                else:
                    copy_file(src_path, dst_path)

        # Symlinks listed in debian/initrd-utils.links: "target link".
        links_file = pkg / "debian" / "initrd-utils.links"
        for raw in links_file.read_text().splitlines():
            line = raw.strip()
            if not line:
                continue
            target, link = line.split()
            link_path = root / link.lstrip("/")
            link_path.parent.mkdir(parents=True, exist_ok=True)
            if link_path.exists() or link_path.is_symlink():
                link_path.unlink()
            link_path.symlink_to("/" + target.lstrip("/"))

        # os-release (generated from the template during the upstream debuild).
        os_release = (
            (pkg / "os-release.in").read_text().replace("@IMAGE_ID@", "IncusOS")
        )
        (root / "usr" / "lib").mkdir(parents=True, exist_ok=True)
        (root / "usr" / "lib" / "os-release").write_text(os_release)

        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "--build", str(root), str(out)],
            check=True,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def build_microcode(src: Path, out: Path):
    root = Path(tempfile.mkdtemp(prefix="microcode-deb-"))
    try:
        control = root / "DEBIAN"
        control.mkdir()
        (control / "control").write_text(
            "Package: microcode-metapackage\n"
            "Version: 0.1\n"
            "Architecture: amd64\n"
            "Maintainer: IncusOS WiFi Build <root@localhost>\n"
            "Depends: amd64-microcode, intel-microcode\n"
            "Section: admin\n"
            "Priority: optional\n"
            "Description: Metapackage for installing CPU microcode\n"
            " Metapackage pinning CPU microcode updates on amd64 builds.\n"
        )
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "--build", str(root), str(out)],
            check=True,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    if len(sys.argv) != 3:
        print(
            "usage: build_debs.py <incus-os-src> <mkosi.packages dir>", file=sys.stderr
        )
        sys.exit(2)
    src = Path(sys.argv[1]).resolve()
    out = Path(sys.argv[2]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    build_initrd_utils(src, out / "initrd-utils_0.1_amd64.deb")
    build_microcode(src, out / "microcode-metapackage_0.1_amd64.deb")


if __name__ == "__main__":
    main()
