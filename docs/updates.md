# Updates, rollback and recovery

IncusOS is an A/B appliance OS: ESP, seed-data, two signed usr slots with
dm-verity, encrypted root slots and scratch partitions. Each build carries a
signed UKI, usr image, verity data, manifests and a signed update index. The
provider (`provider.yaml`) points at an update server; IncusOS verifies the
S/MIME-signed index, hash-verifies downloads, stages the inactive slot and
switches on reboot. Rollback is manual.

## Custom update channel

Because the image embeds our personal update CA and UKI signing key, upstream
update servers cannot verify against our image and we cannot install upstream
updates. The real seed points `provider.yaml` at `UPDATE_SERVER_URL` with our CA
(`keys/update-ca.crt`) and `update.yaml` at channel `custom`. Baked
`incus`/`gpu-support` apps are installed before the startup update check, and
the production policy sets `skip_startup_check: true` because `update-server`
starts later; scheduled maintenance-window checks (03:30-05:00, every 6h) and
manual API checks run once it is reachable.

## Publishing

```bash
./bin/mise run publish:update -- --version <VER>
```

Rebasing the local patches onto a newer upstream revision and rebuilding is
covered in
[development.md](development.md#updating-upstream-incusos); a new upstream
revision needs a fresh image and a new published version.

Never reuse one version for a test and a production build: `mkosi.output`
accumulates both `IncusOS_<version>.usr-*.raw` sets, and the test overlay's
manifest carries test-only packages. `publish_update.py` refuses duplicate
usr/verity artifacts, test-only manifest packages and an existing
`<mirror>/<version>` directory (the publisher would otherwise skip it without
regenerating the index).

`scripts/publish_update.py` runs `generate-manifests`, packages deterministic
gzip artifacts in `image-<version>-amd64.zip`, builds
`SecureBootKeys_<version>.tar.gz` from
`keys/incusos/certs/efi/updates/*.auth` (must be gzip because the provider
streams assets through a gzip reader), and calls upstream `image-publisher sync`
signing with the `update-E1` leaf chained to `root-E1`. Mirror layout is
`index.json`, `index.sjson`, `index.html`, then `<version>/update.json`,
`update.sjson`, `SecureBootKeys_<version>.tar.gz` and `<version>/x86_64/*.gz`.
`publish:update` keeps the newest two releases by default (`--keep N`
overrides): older `<mirror>/<version>` directories are pruned before
`image-publisher sync` regenerates the index.

The `update-server` guest serves `/srv/update-mirror` on 8080; bootstrap stages
`out/update-mirror/` into `/srv/update-mirror/os`. Reconciliation does not
restage it — use `update:stage` to push a published release and its index into
the guest.

## Rollout

Operator tasks drive staging and application from the checkout; they build an
isolated Incus client config from `keys/admin-client.*` and the host's pinned
TLS certificate (same as the `dr:*` tasks) and default `--host` to `$ATLAS_HOST`.

```bash
./bin/mise run update:stage -- --host atlas      # push newest local release + index, verify
./bin/mise run update:apply -- --host atlas      # full update check, wait for reboot, verify
./bin/mise run update:verify -- --host atlas     # read-only update/guest/health check
./bin/mise run update:rollout -- --host atlas    # stage then apply
```

`update:stage` verifies the local `update.json` (single usr/verity/signature
set, file sizes and sha256), removes remote releases no longer in the local
mirror, pushes the version directory and root index files with per-file
progress, then compares remote sizes and checks the HTTP-served index and
`update.json` from `mgmt`. `update:apply` triggers `POST
/os/1.0/system/update/:check` with `{}`, waits for `os_version` to become the
target release (`--timeout`, `--interval`), and runs `update:verify` with
health-check retries (`--settle`; `--no-verify` skips). `update:verify` checks
`os_version`/update state/incus app, all guests RUNNING and
`scripts/health_checks.py` on `mgmt`.

The wired recovery interface and route metrics are applied to an existing
install with:

```bash
./bin/mise run network:apply -- --host atlas --dry-run
./bin/mise run network:apply -- --host atlas
```

## Staging, rollback and recovery

Secure Boot key updates: a full update check compares against
`SecureBoot.Version`; the tarball contains KEK/db/dbx `.auth` files, one
variable is appended per boot via `efi-updatevar` with TPM PCR7 binding, and
the next boot confirms it (`VerifySecureBootUpdateApplied`). If firmware drops
it, enroll from firmware setup. Manual checks from a trusted client:
`POST /os/1.0/system/update/:check` with `{}` (full), `{"os_only":true}` or
`{"skip_secure_boot":true}`.

Rollback is not automatic: IncusOS keeps the previous slot but strips
systemd-boot boot-counting suffixes and relies on UKI profiles, so a failed new
boot does not revert. Select the previous image at the boot menu or call
`POST /1.0/system/:reboot` with
`{"next_boot_version":"oldest"|"current"|"newest"}`. On the backup slot,
`os_version_next` names the newer release, version-tied apps revert, and update
checks skip re-staging the problematic version; reboot with `"newest"` to
return. An unbootable slot needs boot-menu selection or removing the newer UKI.
In QEMU/OVMF, systemd-boot 263 ignored `next_boot_version: oldest`, so the E2E
harness removes the newer UKI to exercise backup; verify API/boot-menu selection
on physical hardware.

Recovery media is upstream `RESCUE_DATA` (not automated). Reinstall by building
a site image with `install.yaml`; upstream
`force_install`/`force_install_confirmation` wipe an existing installation and no
default reinstall template is included.

Post-update check: `scripts/health_checks.py` on `mgmt` should pass; host A/B
rollback does not protect guest disks or data.
