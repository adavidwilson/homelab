# Installation and provisioning

## Seed files and modes

`scripts/make_seed.py` renders install seed tar archives (placed in the
seed-data partition) from templates in the script and (for real mode) secret
files in `secrets/` plus `site.env`:

| Mode | Files | Purpose |
|---|---|---|
| `base` | `install.yaml`, `applications.yaml`, `incus.yaml`, `update.yaml` | Public, credential-free seed (base image seed tar area is empty; the baked Incus + gpu-support app header is separate). |
| `test-wired` | above + `network.yaml` (virtio NIC MAC, DHCP), `kernel.yaml` (serial console), `probe.yaml`, `provider.yaml` | QEMU E2E wired baseline. |
| `test-wifi` | above + `wifi.yaml` (SSID `incusos-test`/PSK `incusos-test-psk`), Wi-Fi `network.yaml` with `hwaddr: auto` and LAN-drop rules | QEMU E2E Wi-Fi with the in-image mac80211_hwsim/hostapd AP simulator. |
| `test-tailnet` | `test-wifi` + real `services.yaml` Tailscale auth key + `real_tailnet_test: true` probe | QEMU real tailnet join test (`scripts/test_real_tailnet_e2e.py`); uses the reusable operator auth key. |
| `real` | `network.yaml` (Wi-Fi auto + Tailscale UDP 41641 accept + drop), `wifi.yaml` (from secrets), `services.yaml` (Tailscale), `provider.yaml` (custom update URL + update CA), `install.yaml` (strict Secure Boot + NVMe target), `applications.yaml` (incus), `incus.yaml` (admin client cert in preseed + defaults), `update.yaml` (custom channel, 6h checks, maintenance window, auto-reboot) | Deployment site seed. Rendered from `secrets/wifi-ssid`, `secrets/wifi-password`, `secrets/tailscale-authkey`, `keys/admin-client.crt`, `keys/update-ca.crt`, and `site.env`. |

`real` mode refuses to render if Wi-Fi credentials or the Tailscale key look
like placeholders (override with `--allow-placeholder` **only** for producing
a clearly non-deployable demo image; the README calls this out).

### `site.env` variables

Copy `site.env.example` to `site.env`:

* `SITE_HOSTNAME` — IncusOS hostname (default `atlas`).
* `SITE_TIMEZONE` — IANA timezone (default `America/New_York`).
* `LAB_DOMAIN` — delegated lab DNS zone for your Caddy/tailnet services
  (placeholder `lab.example.com`; nothing in the build assumes a real domain).
* `UPDATE_SERVER_URL` — base URL of your signed custom update mirror (must
  serve `index.sjson` at its root; e.g. `https://updates.<lab-domain>/os` or
  an internal HTTP URL).
* `UPDATE_CHANNEL` — channel string published with `publish_update.py`
  (default `custom`).

## Two ways to deliver the seed

### Option A — one-USB site image (simple, secret-bearing)

```bash
python3 scripts/make_site.py --mode real --base-version <VER> --out-prefix out/deploy/atlas
```

Creates `out/deploy/atlas.iso` and `out/deploy/atlas.img` with the rendered
seed tar injected into the `seed-data` partition, plus a copy of the seed tar
and checksums. The image contains the Wi-Fi PSK and Tailscale auth key in
plaintext in its seed partition. Treat the file as a secret; after
installation the target disk's seed partition is scrubbed on first boot, but
destroy/overwrite the USB media when done and treat the stored ISO accordingly.
Use a pre-approved Tailscale auth key (revoke/rotate it after installation)
and rotate the Wi-Fi PSK if media is lost.

### Option B — base image + separate SEED_DATA USB (recommended)

```bash
python3 scripts/make_site.py --mode real --base-version <VER> \
    --out-prefix out/deploy/atlas --separate-seed
```

Creates:

* `out/deploy/atlas.iso` / `atlas.img` — public base image with an **empty**
  seed tar area (no credentials; it contains only the baked signed Incus and
  gpu-support app header/artifacts).
* `out/deploy/atlas-seed.img` — a 16 MiB FAT filesystem labelled `SEED_DATA`
  containing all rendered seed files.
* `out/deploy/atlas.seed.tar` — the seed tar (kept for record; guard it).

Write the base image and the seed image to two USB sticks. Boot the base
image USB with the seed USB attached (both visible to firmware). IncusOS's
seed loader prefers `/dev/disk/by-partlabel/SEED_DATA` or
`/dev/disk/by-label/SEED_DATA` over the media's own `seed-data` partition; the
installer reads `install.yaml` from the external seed, installs, then
`CleanupPostInstall` copies the other seed files (except `install.*`) to the
target's seed partition. First boot merges Wi-Fi settings, applies services,
saves state, and scrubs credentials from the target seed partition. Remove the
seed USB after install.

## Boot and install flow (unattended)

1. Write the image to a USB stick (`dd if=out/deploy/atlas.img of=/dev/sdX
   bs=4M status=progress conv=fsync`; the `.iso` works for virtual CD-ROM;
   both are GPT disk images — the ISO uses 2048-byte logical sectors).
2. Firmware: enable UEFI boot, TPM 2.0 (Intel PTT), Secure Boot **Setup Mode**
   if the firmware supports custom keys (clear keys / restore setup mode).
   Disable CSM/Legacy boot. Set USB as first boot device if needed.
3. Boot the USB. On first boot in Setup Mode, systemd-boot enrolls the image's
   embedded Secure Boot keys (`\loader\keys\auto`) and reboots automatically.
4. The installer finds the `install.yaml` seed, selects the NVMe target
   (`bus: nvme`, ≥50 GiB), checks Secure Boot is enabled and TPM 2.0 works,
   wipes/partitions the disk (with encryption), copies the ESP/seed/verity/usr
   partitions, saves `IncusOSInstallComplete` in firmware variables, detaches
   conceptually, and reboots after ~5 s (`force_reboot: true`). Remove the USB
   when it reboots (or leave it; if re-booted with install media attached,
   IncusOS detects the completed flag and asks for media removal rather than
   reinstalling).
5. First installed boot: TPM unseals the disk; IncusOS starts; `ApplyWifiSeed`
   merges `wifi.yaml` into `network.yaml`, writes the iwd profile in
   `/var/lib/iwd`, starts iwd; networkd DHCPs on `wlan0`; the configured
   firewall is applied; credentials are scrubbed from the seed partition.
   `incus-osd` installs the baked signed `incus.raw` and `gpu-support.raw`
   sysexts from the seed-data partition and starts Incus (and the GPU support
   extension) without waiting for an external update server;
   `apply_defaults` creates storage pool `local`, default network `incusbr0`,
   and trusts the admin client certificate from `incus.yaml`; if
   `services.yaml` enables Tailscale, `tailscaled` joins the tailnet with the
   one-time auth key.
6. From a machine on the tailnet, run the operator bootstrap
   (`scripts/bootstrap.sh --host <tailnet-ip>` or `make bootstrap HOST=...`)
   with the admin client certificate in `keys/admin-client.crt/key`. It creates
   `homelab0` and the management guest, initializes it, deploys the service
   guests and hands OpenTofu state to the management guest's reconciliation
   timer (`docs/bootstrap.md`).

### Manual steps that cannot be assumed unattended

* Enabling TPM 2.0 (Intel PTT) and UEFI boot in firmware.
* Enrolling custom Secure Boot keys: automatic **only if** firmware exposes
  Setup Mode/`loader/keys/auto` support. On N100 firmware without custom-key
  enrollment, either keep the firmware's Microsoft keys (our UKIs are not
  signed by Microsoft, so Secure Boot would fail to boot the image) or use
  the degraded template `seed/templates/install-degraded.yaml` (adds
  `security: {missing_secure_boot: true}`), disable Secure Boot, and rely on
  TPM-sealed encryption; this is a deliberate, documented security trade-off.
* Approving Tailscale subnet route `10.10.0.0/24` in the tailnet admin console
  (and confirming the machine appears; auth key approval if your tailnet
  requires device approval).
* Running the operator bootstrap to deploy management, update-server, Caddy
  and other guests (see `docs/bootstrap.md` and `docs/guests.md`).
* Retrieving the auto-generated LUKS recovery key from the IncusOS console/API
  (the TUI warns until retrieved); store it offline. Needed for recovery if
  TPM measurements change (firmware update/BIOS setting change).

## Recovery key note

On first boot IncusOS auto-generates an encryption recovery key and binds
LUKS to TPM PCRs. It is shown in the TUI/API (`/1.0/system/security` or
`incus admin os system security show` path in upstream docs) and should be
retrieved and stored out-of-band. A firmware/BIOS update that changes Secure
Boot measurements will require this key.

## Seed templates

`seed/templates/` contains reference YAML files (rendered files are generated
by `scripts/make_seed.py`; the templates document every field):

* `network.yaml`, `wifi.yaml`, `install.yaml`, `install-degraded.yaml`,
  `incus.yaml`, `services.yaml`, `update.yaml`, `provider.yaml`,
  `applications.yaml`, `kernel.yaml`.

## Updating an existing installation

Host updates come from the custom channel (`docs/updates.md`). Wi-Fi config
survives updates because the state file and `/var/lib/iwd` are on the
persistent encrypted partition (cleanup allowlist includes `var/lib/iwd`);
`provider.yaml`/`update.yaml` live in the state after first boot. A seed
partition is not consulted for network config on later boots once state is
saved.
