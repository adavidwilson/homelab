# Installation, seeds and bootstrap

The image is Wi-Fi-ready on first boot: it joins Wi-Fi and the tailnet, installs
the baked signed `incus` and `gpu-support` sysexts, and contains no management
guest or bootstrap service. From a tailnet machine,
`./bin/mise run bootstrap -- --host <tailnet-ip>` then creates `homelab0`,
`mgmt` and the service guests using the same OpenTofu root and Ansible
playbooks as reconciliation.

## Seeds and site settings

`site.env` (copy `site.env.example`) holds non-secret site settings: hostname,
timezone, delegated lab domain, update URL/channel, ACME mode/email and
`ENABLE_HERMES`. Create `secrets/wifi-ssid`, `secrets/wifi-password`,
`secrets/tailscale-authkey` and `secrets/desec-token` in a 0700 directory with
0600 files, plus the key files listed by `./bin/mise run secrets:check`; never
commit or print values.

`scripts/make_seed.py` renders `base`, `test-wired`, `test-wifi`, `test-tailnet`
and `real` seed tars (`scripts/make_seed.py` defines fields; `seed/templates/install-degraded.yaml` shows the degraded variant). `real` refuses
placeholder credentials unless `--allow-placeholder`; it uses `secrets/`,
`keys/admin-client.crt`, `keys/update-ca.crt` and `site.env`.

## USB install and first boot

Default delivery: `./bin/mise run dist:site -- <ver>` builds
`out/deploy/atlas.{iso,img}` (public base image, empty seed tar area, no
secrets), `atlas-seed.img` (16 MiB FAT labelled `SEED_DATA`) and
`atlas.seed.tar` (guard it). Write both images to separate USB sticks.
`--single-usb` embeds the seed in one image; that image and its `.seed.tar`
contain the Wi-Fi PSK and Tailscale auth key in plaintext until the installed
disk is scrubbed on first boot — treat them as secrets, rotate credentials if
media is lost, and destroy the USB when done. Remove the seed USB after install.

Write `.img` with `dd` (`bs=4M conv=fsync`); `.iso` is a GPT disk image with
2048-byte sectors for virtual CD-ROM/ISO boot, not ISO9660 (use `.img` if
firmware cannot boot it). Enable UEFI (CSM off), TPM 2.0 (Intel PTT) and Secure
Boot. In firmware Setup Mode, first boot auto-enrolls the image's keys from
`\loader\keys\auto` and reboots. The installer selects the NVMe target
(`bus: nvme`, ≥50 GiB), requires Secure Boot and TPM, encrypts the disk and
reboots; remove USB media when done. If firmware has no custom-key enrollment,
either enroll generated `.auth` files manually or use
`seed/templates/install-degraded.yaml` (`security.missing_secure_boot: true`),
which disables Secure Boot but keeps TPM-sealed encryption as an explicit
trade-off.

First boot merges `wifi.yaml`, writes the iwd profile, DHCPs on `wlan0`, scrubs
credentials from the target seed partition, installs baked apps, creates Incus
defaults and joins Tailscale if configured. The real seed also expects the wired
Ethernet port (`ethernet`, `hwaddr: auto`): it DHCPs when a cable is present and
takes routing priority over Wi-Fi (`route_metric` 100 vs 600), and serves as the
LAN recovery endpoint described in `docs/operations.md`. Manual steps: firmware
settings, approving the `10.10.0.0/24` Tailscale subnet route, and storing the
LUKS recovery key offline as described in `docs/security.md`.

## Operator bootstrap

Bootstrap needs a tailnet machine with the pinned operator tooling,
`keys/admin-client.{crt,key}`, `secrets/desec-token`, `site.env`,
`out/artifacts/caddy` (+ `.sha256`) from `build:caddy`, and
`out/update-mirror/index.json` from `publish:update`. It packages a clean repo
snapshot with `scripts/make_repo_bundle.py` (no secrets, keys, build outputs or
`.git`; includes `mgmt/`), creates `homelab0` and `mgmt`, installs the
management loop with `mgmt/install.sh --deploy-pubkey ... --no-start`, creates
all catalog guests, runs `site.yml`, stages the update mirror into
`update-server`, copies OpenTofu state to `mgmt`, pins the Hermes SSH host key,
applies host monitoring settings and starts the timers. Re-running is
idempotent and reuses state/credentials; use the reconciliation loop for day-2
changes, not bootstrap.

Bootstrap also enables `homelab-backup.timer`, but no backup runs until an
operator configures a target with `dr:target:add` (the timer exits with status
`disabled`). Configure the ODROID/SFTP primary, offsite mirror and optional
rotated drive from `docs/disaster-recovery.md`; `dr:kit:backup` should follow
target setup. For a fresh-host disaster recovery, do **not** run this bootstrap
script: install the host image/seed and use `dr:restore` as described in
`docs/disaster-recovery.md`.

## Target hardware (Intel N100)

Target: N100 mini-PC (16 GB RAM, 512 GB NVMe, UEFI, TPM 2.0/Intel PTT, Wi-Fi
only, Quick Sync). Intel AX101/AX201/AX211 need `iwlwifi`, `firmware-iwlwifi`
and `wireless-regdb` (included); Realtek/MediaTek variants need extra
firmware/modules not included — check `lspci -nnk` before building. WPA3-SAE
depends on driver/hardware support; the regulatory domain is not configured
automatically. The image keeps i915 and bakes `gpu-support` (open GPU stack and
firmware; NVIDIA userland and kernel modules skipped); pass `/dev/dri` and
install i915 userland for Quick Sync transcoding. The install target is the
sole NVMe ≥50 GiB and existing partition tables are refused unless force-install
is configured.

Still hardware-specific and manual: physical Secure Boot enrollment on
restrictive firmware, WPA3/chipset/firmware capture, wired-ethernet DHCP
recovery testing on the N100, recovery-key restore, firmware boot-menu
rollback, TUI footer, and power/transcode checks.
