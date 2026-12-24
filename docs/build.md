# Building the image

The production image is a rootless build of the pinned upstream IncusOS tree
plus `patches/*.patch`. The canonical build runs inside the ephemeral Debian 13
builder VM via `./bin/mise run build:image`; see `docs/development.md` for the
builder lifecycle and host prerequisites.

## Builder requirements

The builder VM is provisioned by `builder:create` from the pinned Debian 13
cloud image (`env/toolchain/versions.env`) and receives the shared toolchain in
`env/toolchain/`:

- mkosi 27.1 (from the pinned upstream source archive, matching upstream's
  27.x expectation), Go 1.27.5, Python venv tools, `dpkg-deb`, `openssl`, git,
  mtools (`mcopy`/`mdir`/`mdel`/`mmd`/`mattrib`), efitools (`cert-to-efi-sig-list`,
  `sign-efi-sig-list`), sbsigntool (`sbverify`), QEMU, OVMF, swtpm and Podman;
- no loop devices, root mounts or privileged installs are required in the
  build path. mkosi runs in its own unprivileged sandbox;
- the two helper `.debs` are built with `dpkg-deb --root-owner-group` by
  `scripts/build_debs.py` instead of `debuild`/debhelper;
- Secure Boot/random-seed injection uses mtools on the raw image without loop
  mounts (`scripts/inject-secure-boot-vars.sh` is patched to drop its root
  requirement);
- raw GPT image → 2048-byte-sector ISO conversion is pure Python in
  `scripts/gpt.py`, preserving every partition's offset so seed injection
  offsets match both media;
- QEMU E2E tests run as the unprivileged builder user with `/dev/kvm`; TPM uses
  `swtpm` (installed by the toolchain).

`scripts/build.sh` checks the required commands in `PATH` and exits with an
error naming any missing tool; it never attempts a privileged install. For a
custom builder, install `mkosi` 27.1, Go 1.27.x, mtools, efitools, sbsigntool,
QEMU/OVMF, swtpm, dpkg and Python packages (PyYAML for tests/seed checks);
pinned versions live in `versions.lock` and `env/toolchain/versions.env`.

## One-command build

```bash
./bin/mise run build:image -- 202612241200
```

Steps performed under `out/` (never writing secrets; `secrets/` is only read
by seed rendering, not by the image build):

1. **Upstream fetch** — clones `https://github.com/lxc/incus-os.git` (or
   reuses `out/src/incus-os`), checks out the pinned commit from
   `upstream.lock`, resets tracked files and removes untracked build state.
2. **Patch application** — applies all `patches/*.patch` in filename order
   (`0001` Wi-Fi support, `0002` rootless build/app filters, `0003` baked
   applications, `0004` idempotent seed preseed certificates) with `git apply`.
   It fails loudly if a patch no longer applies; it never silently drops a
   change.
3. **Subimage selection** — moves unused `mkosi.images/*` directories out of
   the build tree (default keeps `base incus debug gpu-support`; change with
   `--images`). `app-build` receives the same list via `INCUSOS_IMAGES`.
4. **Test overlay (optional `--test`)** — copies `test/overlay/` into
   `mkosi.images/base/mkosi.extra/` and adds `95-test.conf` with test-only
   packages (`bash`, `dnsmasq-base`, `hostapd`, `iputils-ping`, `iw`, `jq`).
   Production builds remove previous test overlay files and never include them.
5. **Personal signing keys** — on first build (no `keys/incusos/`), runs
   upstream's `scripts/test/generate-test-certificates.sh` and
   `generate-secure-boot-vars.sh` in the build tree, then stores `certs/` and
   `incus-osd/certs/files/` in `keys/incusos/` (chmod 700). Later builds
   restore from `keys/incusos/`; deleting that directory rotates all keys
   (existing appliances stop trusting updates/UKIs until reinstalled). Public
   `mkosi.crt` is copied to `keys/mkosi.crt`; public `update-E1.crt` to
   `keys/update-ca.crt` for seed rendering. The DB signing key is selected and
   public DB certs are copied into `/usr/lib/verity.d/` in the image.
6. **Go binaries** — `make incus-osd flasher-tool generate-licenses
   generate-manifests image-publisher initrd-utils` (Go 1.27.5), and the
   patched `incus-osd` binary is installed into the base image.
7. **Helper debs** — copies `incus-osd/initrd-utils` and `repart.d` into the
   package dir and runs `scripts/build_debs.py`:
   `initrd-utils_0.1_amd64.deb` (with `Replaces: base-files` so its
   `/usr/lib/os-release` wins) and `microcode-metapackage_0.1_amd64.deb`.
8. **Application artifacts** — `app-build/build-applications.py` with
   `INCUSOS_IMAGES="base incus debug gpu-support"` builds the application
   sysexts, including `linux-firmware-gpu` and the base image's GPU modules
   (i915/xe/amdgpu/nouveau/ivpu). `INCUSOS_SKIP_APPS` defaults to
   `nvidia-driver nvidia-open-gpu-kernel-modules`, so proprietary NVIDIA
   userland and kernel modules are omitted. `--skip-apps` reuses artifacts
   from a previous build for fast image iteration.
9. **mkosi build** — writes the chosen version (or UTC `YYYYMMDDHHMM`) to
   `mkosi.version` and runs `mkosi -f --cache-dir out/cache/mkosi build`;
   output is in `out/src/incus-os/mkosi.output/`.
10. **Signing and baked-app injection** — `scripts/inject-secure-boot-vars.sh`
    writes `keys/`, `mkosi.der` and DB/KEK/PK `.auth` files to the ESP;
    `scripts/inject-random-seed.sh` adds a systemd random seed;
    `scripts/inject_baked_incus.py` writes the baked-app JSON header at
    seed-data offset 16 MiB and stores `incus.raw` plus `gpu-support.raw` back
    to back from 64 MiB with per-file SHA-256 digests.
11. **Artifacts** — copies the raw disk image to
    `out/images/incusos-wifi-<ver>.img`, converts it to
    `incusos-wifi-<ver>.iso` with `scripts/gpt.py raw2iso`, writes SHA-256
    sums, and copies `incus.raw`, `debug.raw`, `gpu-support.raw`,
    `base.manifest` and `gpu-support.manifest` to `out/artifacts/` with the
    image name prefix. Logs are in `out/logs/`.

`--clean` removes `out/src/incus-os` first (full re-clone and app rebuild).
The build is reproducible from a clean checkout modulo upstream/apt package
availability at build time, pinned tags in the upstream app-build config and
the chosen version; personal keys are deterministic inputs once stored.

## Local files vs upstream

- `patches/*.patch` are the only changes to upstream files. Regenerate them
  after editing the build tree:

  ```bash
  cd out/src/incus-os
  git add -N <new local files>
  git diff --binary -- <production paths> > ../../../patches/0001-....patch
  ```

- Everything else in this repository (`scripts/`, `test/overlay/`,
  `seed/templates/`, `tests/`, `docs/`) is project code layered on top.
- Never edit files inside `out/src/incus-os` and expect changes to persist;
  `scripts/build.sh` resets tracked files and reapplies patches.

Current patch contents are summarized in `docs/architecture.md`.

## Signing keys and Secure Boot updates

- `keys/incusos/certs/` holds the personal CA/Secure Boot/update private and
  public keys; `keys/incusos/certs-files/` holds the public certs embedded in
  the image. `keys/admin-client.{key,crt}` is the Incus/IncusOS API admin
  client pair; `keys/update-ca.crt` and `keys/mkosi.crt` are public copies
  used by seed rendering/validation. `keys/` and `secrets/` are gitignored.
- Public certificates are embedded in images; private keys are never embedded
  (only `mkosi.der`, `verity.d` public certs and `incus-osd/certs/files`
  public certs go into the image). Back up `keys/` encrypted offline: losing it
  prevents signing updates that installed appliances trust, forcing reinstall.
- Signed KEK/`db`/`dbx` updates are distributed in
  `SecureBootKeys_<version>.tar.gz` (gzip-compressed tar because the provider
  streams every asset through a gzip reader), built by
  `scripts/publish_update.py` from `keys/incusos/certs/efi/updates/*.auth`
  and published as an `update-secureboot` index entry. Replacing the
  root/update/PK chain still requires a new image/install; see
  `docs/updates.md` for applying updates and `docs/security.md` for key
  handling.

## Rootless build notes

- `scripts/build.sh` does not use the upstream Makefile's `sudo`/loop-device
  ISO path; `scripts/gpt.py raw2iso` replaces it.
- Upstream builds Sphinx docs, all app images and NVIDIA kernel modules; our
  patches skip docs, NVIDIA userland/kernel modules and unused subimages so the
  build completes unattended without root.
- `out/src/incus-os/app-build/` caches the large `linux-firmware` checkout
  between builds; `--skip-apps` is intended for iteration after app artifacts
  are valid.
