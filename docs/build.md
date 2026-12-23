# Building the image

## Builder requirements and environment restrictions

The supported builder is a Debian 13 (trixie) VM with **no root** access, as in
the original development environment (8 vCPU, 24 GB RAM, nested KVM, rootless
Podman, no loop devices). Nothing in the build path requires root:

* `mkosi` runs in its own unprivileged sandbox (verified with mkosi 27.1 on
  Debian 13; the upstream Makefile's `sudo`/loop-device steps are not used).
* The two helper `.debs` are built with `dpkg-deb --root-owner-group` by
  `scripts/build_debs.py` instead of `debuild`/debhelper.
* Security/random-seed injection uses mtools (`mcopy`/`mdel`/`mmd`) on the
  raw image without loop mounts; `scripts/inject-secure-boot-vars.sh` was
  patched to drop its root check.
* Raw GPT image → 2048-byte-sector ISO conversion is done by
  `scripts/gpt.py` (pure Python: GPT structures copied verbatim, same byte
  offsets for every partition, so seed injection offsets match both media).
* QEMU end-to-end tests run as the unprivileged user with KVM (`/dev/kvm`
  access); TPM uses `swtpm` from `~/.local/tools`.

Tools used in the reference environment (all user-local, because package
installs required root):

| Tool | Version / source |
|---|---|
| mkosi | 27.1 from `git clone -b v27.1 https://github.com/systemd/mkosi.git` then `pip install --user --break-system-packages` (PyPI has no `mkosi` distribution; `python3.13-venv`/ensurepip is absent on the builder). |
| Go | 1.27.5 from `https://go.dev/dl/go1.27.5.linux-amd64.tar.gz` → `~/.local/go` (`export PATH=~/.local/go/bin:$PATH`). |
| efitools | `cert-to-efi-sig-list`, `sign-efi-sig-list` unpacked from Debian `efitools` deb into `~/.local/tools/usr/bin` and symlinked into `~/.local/bin`. Needed once to generate the personal key chain. |
| mtools | `mcopy`/`mdir`/`mdel`/`mmd`/`mattrib`/`mformat`/`mlabel` unpacked from Debian `mtools` into `~/.local/tools`; used by build/seed/inject/validate scripts. |
| sbsigntool | `sbverify` unpacked for optional UKI signature validation (`sbverify`). |
| swtpm + libtpms0 + swtpm-libs | For QEMU TPM 2.0 in tests; `swtpm` needs `LD_LIBRARY_PATH=~/.local/tools/usr/lib/x86_64-linux-gnu:~/.local/tools/usr/lib/x86_64-linux-gnu/swtpm` (handled by `scripts/test_e2e.py`). |
| QEMU + OVMF | Host QEMU 10.0.13 and `/usr/share/OVMF/OVMF_CODE_4M.secboot.fd` + `OVMF_VARS_4M.fd` (already present on the reference builder). |
| Python packages | Standard library + PyYAML (for tests/make_seed checks). |

If a required tool is absent, `scripts/build.sh` exits with a message naming
it; no privileged install is attempted. A rootful builder can instead install
`mkosi golang-any mtools efitools sbsigntool swtpm qemu-system-x86 ovmf`
from Debian and run the same scripts from `PATH`.

## One-command build

```bash
bash scripts/build.sh --version 202612211627
```

Steps performed (all under `out/`, never touching `secrets/` except reading):

1. **Upstream fetch** — clones `https://github.com/lxc/incus-os.git` (or
   reuses `out/src/incus-os`), checks out the pinned commit from
   `upstream.lock`, resets tracked files.
2. **Patch application** — applies all `patches/*.patch` in order
   (`0001` Wi-Fi support, `0002` rootless build adjustments and app-skip
   filter, `0003` baked applications and management firewall exception,
   `0004` idempotent-seed certificate handling on app updates) with
   `git apply`. Fails loudly if the
   pinned upstream moves and a patch no longer applies; never silently drops a
   change.
3. **Subimage selection** — moves unused `mkosi.images/*` directories out of
   the build tree (default keeps `base incus debug gpu-support`; set `--images`
   to change) so mkosi builds only what this appliance needs. `app-build` is
   told the same list through `INCUSOS_IMAGES`.
4. **Test overlay (optional `--test`)** — copies `test/overlay/` into
   `mkosi.images/base/mkosi.extra/` and adds
   `mkosi.images/base/mkosi.conf.d/95-test.conf` (packages `bash`,
   `dnsmasq-base`, `hostapd`, `iputils-ping`, `iw`, `jq`). Production builds
   never include this overlay.
5. **Personal signing keys** — on first build, if `keys/incusos/` is absent,
   runs upstream's `scripts/test/generate-test-certificates.sh` and
   `generate-secure-boot-vars.sh` inside the build tree, then stores the
   resulting `certs/` and `incus-osd/certs/files/` in `keys/incusos/`
   (chmod 700). Subsequent builds restore from `keys/incusos/`; delete that
   directory only if you intend to rotate all keys (existing appliances will
   stop trusting updates/UKIs until reinstalled). The public `mkosi.crt` is
   copied to `keys/mkosi.crt` for validation. The public update CA
   (`update-E1.crt`) is copied to `keys/update-ca.crt` for seed rendering.
   `scripts/test/switch-secure-boot-signing-key.sh 1` selects the Secure Boot
   DB key and generates `mkosi.der`; the DB certs are copied into
   `/usr/lib/verity.d/` in the image.
6. **Go binaries** — `make incus-osd flasher-tool generate-licenses
   generate-manifests image-publisher initrd-utils` (Go 1.27.5).
7. **Helper debs** — copies `incus-osd/initrd-utils` and `repart.d` into the
   package dir and runs `scripts/build_debs.py`:
   * `initrd-utils_0.1_amd64.deb` (with `Replaces: base-files` so its
     `/usr/lib/os-release` overrides base-files), and
   * `microcode-metapackage_0.1_amd64.deb`.
8. **Application artifacts** — `app-build/build-applications.py` with
   `INCUSOS_IMAGES="base incus debug gpu-support"` clones/builds
   `linux-firmware-base`, `tailscale`, `netbird`, `kpx` (and re-packages the
   already-built `incus-osd`) and, for the gpu-support image, `linux-firmware-gpu`
   (i915/xe/amdgpu/nvidia firmware). `INCUSOS_SKIP_APPS` defaults to
   `nvidia-driver nvidia-open-gpu-kernel-modules`, so the gpu-support sysext
   carries the open GPU stack and firmware without proprietary NVIDIA userland
   or kernel-module sources. `--skip-apps` skips this step when the artifacts
   from a previous build are still valid (fast image iteration).
9. **mkosi build** — writes `mkosi.version` to echo the chosen version (or UTC
   `YYYYMMDDHHMM`) and runs `mkosi -f --cache-dir out/cache/mkosi build`.
   Output in `out/src/incus-os/mkosi.output/`.
10. **Signing and baked-app injection** — `scripts/inject-secure-boot-vars.sh`
    (writes `keys/`, `mkosi.der`, DB/KEX/PK `.auth` files to the ESP),
    `scripts/inject-random-seed.sh` (random seed file for systemd) and
    `scripts/inject_baked_incus.py` (writes the baked-app header at seed offset
    16 MiB and stores `incus.raw` plus `gpu-support.raw` back to back from
    offset 64 MiB with per-file SHA-256 digests).
11. **Artifacts** — copies the raw disk image to
    `out/images/incusos-wifi-<ver>.img`, converts it to
    `out/images/incusos-wifi-<ver>.iso` with `scripts/gpt.py raw2iso`,
    writes SHA-256 sums, and copies `incus.raw`, `debug.raw`, `gpu-support.raw`,
    `base.manifest` and `gpu-support.manifest` to `out/artifacts/`. Logs are in
    `out/logs/`.

`--clean` deletes `out/src/incus-os` first (full re-clone + full app rebuild).
The build is reproducible from a clean checkout modulo: upstream/apt package
versions available at build time, the pre-built app repositories' pinned tags
in `app-build/applications.json`, and the timestamp version unless
`--version` is specified. Personal keys are deterministic inputs once stored.

## Files maintained locally vs upstream

* `patches/*.patch` are the only changes to upstream files. Regenerate them
  after editing the build tree:

  ```bash
  cd out/src/incus-os
  git add -N <new local files>
  git diff --binary -- <production paths> > ../../../../patches/0001-....patch
  ```

  Current patch contents are enumerated in `docs/architecture.md`.
* Everything else in this repository (`scripts/`, `test/overlay/`,
  `seed/templates/`, `tests/`, `docs/`) is project code layered on top.
* Never edit files inside `out/src/incus-os` and expect them to persist;
  `scripts/build.sh` resets tracked files and reapplies patches.

## Signing keys

* Location: `keys/incusos/certs/` (private + public CA/Secure Boot/update
  keys) and `keys/incusos/certs-files/` (public certs embedded in image).
  `keys/admin-client.key`/`.crt` is the Incus/IncusOS API admin client pair.
  `keys/update-ca.crt` and `keys/mkosi.crt` are public copies used by seed
  rendering/validation.
* `keys/` and `secrets/` are gitignored. Public certificates are embedded in
  images; private keys are **never** embedded (the build only puts
  `mkosi.der`, `verity.d` public certs, and `incus-osd/certs/files` public
  certs into the image). Keep `keys/` out of container images, zips and
  backups shared with others; back it up encrypted offline (losing it means
  you can no longer sign an update that installed appliances trust, and you
  must reinstall them).
* Signed KEK/`db`/`dbx` updates are distributed in
  `SecureBootKeys_<version>.tar.gz` (gzip-compressed tar, because the images
  provider streams assets through gzip), built by `scripts/publish_update.py`
  from `keys/incusos/certs/efi/updates/*.auth` and published as an
  `update-secureboot` index entry. Verified on the N100 on 2026-12-22 (DB-3 and
  the DBX-4 certificate applied and confirmed across reboots). Replacing the
  root/update/PK chain still requires a new image+install; keep `keys/incusos/`
  offline.

## Rootless build limitations encountered

* `python3-venv`/ensurepip is missing → mkosi installed with
  `--break-system-packages` from source; alternatively use a builder image
  with `python3-venv`.
* No loop devices/root → upstream `make build-iso` (`sgdisk`+`losetup`) cannot
  run; replaced by `scripts/gpt.py raw2iso`.
* Upstream `make` also builds Sphinx docs and all app images plus NVIDIA
  kernel modules; our patches skip docs/NVIDIA/subimages as documented so the
  build completes unattended in the unprivileged environment. Measured on the
  reference builder (2026-12-22): clean test build including the app-build
  step (base apps + `linux-firmware-gpu`) **351 s**; warm rebuilds with
  `--skip-apps` (base + incus + debug + gpu-support, bake, raw/ISO) **268–279 s**.
  App-build clones `linux-firmware` (~2.7 GiB) and caches it in
  `out/src/incus-os/app-build/` for the next build.
