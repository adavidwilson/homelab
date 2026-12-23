# Hardware compatibility and target notes (Intel N100)

Target: Intel N100 mini-PC (e.g. Beelink S12 Pro class), 16 GB RAM, 512 GB
NVMe SSD, UEFI, TPM 2.0 (Intel PTT), Wi-Fi only, Intel Quick Sync (iGPU).
First physical bring-up was validated on a real N100 mini-PC on 2026-12-22
(single-USB install, WPA2-class Wi-Fi association, custom Secure Boot keys,
TPM-sealed root/swap, Tailscale join, operator bootstrap, production ACME and
tailnet modalities); see "Physical bring-up status" at the end for what passed
and what still needs checking. Other hardware-specific items remain
vendor/variant-dependent: treat the rest as expected behavior and checks for
your unit.

## Wi-Fi chipset

* Common N100 mini-PC Wi-Fi modules are Intel CNVi/AX101/AX201/AX211 (or
  MediaTek/Realtek in some variants).
  * Intel AX101/AX201/AX211 use `iwlwifi`; the image includes the
    `firmware-iwlwifi` package, `iwlwifi.ko` in the zabbly kernel, and
    `wireless-regdb` for regulatory domains. `iwlwifi` firmware files
    (`iwlwifi-*.ucode`, including AX2xx/QuZ/tyP families in the package)
    are installed in `/usr/lib/firmware`; the module loads automatically via
    PCI modalias.
  * The exact chip ID must be present in the firmware package version used by
    the build. If `iwlwifi` reports "no suitable firmware found" in
    `dmesg`, check `lspci -nnk` on the N100 and whether the firmware file is in
    the package; update/replace `firmware-iwlwifi` in a rebuild or add the
    vendor's ucode via a custom mkosi extra.
  * Some S12 Pro boards ship with a Realtek RTL8821CE/8852BE or MediaTek
    MT7921 instead. Those need their respective firmware packages (and
    possibly `rtw88`/`rtw89`/`mt7921e` modules present in the kernel) — not
    included by default. Check `lspci -nnk` before building.
* **WPA3-SAE**: iwd supports WPA3-Personal when the driver/device does
  (`SAE` capability). QEMU mac80211_hwsim E2E includes a WPA3 mode via
  `TEST_AP_SAE=1`; real hardware SAE support must be verified on the N100.
* **Regulatory domain**: `wireless-regdb` is installed; iwd uses the kernel
  reg domain. If the AP channel is not allowed by the default world domain,
  set the regulatory domain in firmware/firmware or via iwd config? iwd
  doesn't set regdomain; use `iw reg set <CC>` in a custom unit if needed
  (not automated).
* **802.11 bridging limitation**: the appliance intentionally does not bridge
  guests onto Wi-Fi (see `docs/network.md`); this works with any client-mode
  Wi-Fi adapter that supports station mode.

## Firmware, Secure Boot, TPM

* Enable **UEFI** boot (no CSM), **Intel PTT / TPM 2.0**, and **Secure Boot**.
* For custom Secure Boot keys, firmware must support **Setup Mode** (clearing
  PK / loading setup mode). systemd-boot auto-enrols our keys from
  `\loader\keys\auto` on first boot. Many mini-PC firmwares do **not** expose
  custom key enrollment; in that case the signed UKIs will not boot with
  Secure Boot enabled (our keys are not Microsoft-signed). Options:
  1. Disable Secure Boot and install with
     `seed/templates/install-degraded.yaml` (`security.missing_secure_boot:
     true`), keeping TPM 2.0/LUKS sealing. This is weaker boot integrity
     protection and must be an explicit decision.
  2. If firmware has a "Restore Factory Keys"/setup-mode UI allowing `.auth`
     files, enroll the generated `keys/`/`efi/updates/*.auth` files manually
     via the firmware UI or `KeyTool`/`efi-updatevar` from a rescue shell.
* TPM measured boot: PCR policy assumes firmware updates don't change
  measurements; after a BIOS update the LUKS recovery key will be required.
  Retrieve the auto-generated recovery key from the IncusOS console on first
  boot and store it offline.
* OVMF QEMU tests prove the auto-enrollment + TPM + LUKS + signature flow in
  virtual firmware; physical TPM sealing and firmware behavior remain manual
  vendor-specific steps.

## Storage

* Target selector in the real seed: `bus: nvme`, `min_size: 50GiB`; a 512 GB
  NVMe is detected as `/dev/nvme0n1` and must be the only matching target.
  Install wipes existing partition tables on the selected disk (upstream
  `ForceInstall` not set by default; if a GPT already exists install refuses
  unless `force_install` is configured).
* Install creates the upstream partition layout (ESP 2 GiB, seed-data 2 GiB
  with the baked Incus/gpu-support applications behind the seed tar, verity/usr slots,
  encrypted root, `_empty` scratch partitions for A/B re-partitioning).
  `incus` `apply_defaults` creates storage pool `local` (ZFS on the encrypted
  partition); the service layer uses the OpenTofu-managed `homelab0` bridge.

## Graphics / Quick Sync

* The base image has the kernel i915 module and core firmware. The upstream
  **gpu-support application** is built and baked into the image by default:
  its sysext ships the `linux-firmware-gpu` files (i915, xe, amdgpu, nvidia
  and intel/vpu firmware) plus the base image's GPU kernel modules (i915,
  xe, amdgpu, nouveau, ivpu), which the base finalize step splits out into
  `base-gpu-modules`. The proprietary NVIDIA userland (`nvidia-driver`) and
  `nvidia-open-gpu-kernel-modules` are deliberately skipped
  (`INCUSOS_SKIP_APPS`), as is the NVIDIA kernel-module build in the base
  image; the target is Intel-only.
* On first boot `incus-osd` installs the baked gpu-support sysext alongside
  `incus.raw`; the application starts, loads i915/xe as appropriate, and its
  version is tied to the IncusOS release (updated together with OS updates
  and reverted when booting the backup slot).
* For a Jellyfin/Quick Sync container, pass `/dev/dri` into the guest (Incus
  VFIO/GPU device) and install the guest's own i915 userland (e.g.
  `intel-media-va-driver`); hardware transcoding then uses the GuC/HuC
  firmware now present via gpu-support.

## USB installation media

* Write `.img` with `dd` (`bs=4M conv=fsync`); `.iso` is a GPT disk image with
  2048-byte logical sectors, ready for virtual CD-ROM/ISO boot or a USB tool
  that writes it as a disk image (not as an ISO9660 file tree — it is not an
  ISO9660 filesystem, just a GPT disk image with 2048-byte sectors).
* The reference `mkosi`/QEMU test proved USB-storage boot and QMP detach; real
  firmware boot order/USB enumeration differs by vendor — select the USB
  device in the one-time boot menu if needed.
* If the firmware cannot boot from a 2048-byte-sector GPT image on USB, use
  the `.img` (512-byte sectors) variant.

## Expected unverified items checklist for first hardware bring-up

1. `lspci -nnk` Wi-Fi chipset + `dmesg | grep iwlwifi` firmware load.
2. `iwctl device list`/`station wlan0 show` after boot; WPA2 and WPA3 test.
3. Secure Boot state (`efivar SecureBoot`/console) and key enrollment path.
4. TPM presence (`/dev/tpm0`; `incus admin os system security show`/console).
5. Recovery key retrieval and storage.
6. LAN management isolation: from a LAN host, `:8443` must be unreachable;
   only via tailnet.
7. Tailscale join with the pre-approved auth key; approve subnet route
   `10.10.0.0/24` if guests need tailnet access.
8. Run the operator bootstrap and verify all guests; check Hermes VM
   SSH/VNC over the tailnet.

## Physical bring-up status (2026-12-22)

Validated on a real N100 mini-PC from the single-USB site image
(`202612221200` base + real Wi-Fi/Tailscale/deSEC seed; `site.env`
`CADDY_ACME_MODE=production`):

* **Passed**: UEFI/USB boot + unattended install; custom Secure Boot keys
  enrolled (`TestOS` PK/KEK/db certificates present via
  `/os/1.0/system/security`); TPM 2.0 sealing (`root` and `swap` volumes
  `unlocked (TPM)`); real Wi-Fi association with DHCP on `wlan0` (WPA2-class
  network); Tailscale join as `atlas` with `10.10.0.0/24` advertised and route
  approved); operator bootstrap over the tailnet (six guests Running, all play
  recaps 0 failed, 2133 s); production Let's Encrypt wildcard certificate
  issued by deSEC DNS-01 and accepted by system trust; `mgmt` reconciliation
  `healthy` with 23/23 health checks; tailnet client verified DNS names,
  webapp sign-in/basic login/status, SSH root + `hermes`, VNC RFB/VncAuth;
  mgmt-triggered OS-only update check upgraded the host `202612221200` →
  `202612222120` with `auto_reboot` (~4 min reboot, six guests Running,
  23/23 health, HTTPS redirect/SSH/VNC re-verified); later full update checks
  from `mgmt` applied and confirmed both pending Secure Boot key updates
  (`TestOS - Secure Boot 3 R1` in `db`, `TestOS - Secure Boot 4 R1` in `dbx`)
  across two reboots, finishing with `needs_reboot=false` and 23/23 health.
  Recovery keys were rotated on 2026-12-22 and marked retrieved
  (`encryption_recovery_keys_retrieved=true`); the host was then live-upgraded
  to `202612230030` (~38 s reboot, 23/23 health), where `patches/0004` removed
  the boot-time `admin` certificate error and Incus fallback HTTPS listener
  warning on both the version-change boot and a subsequent reboot.
* **Still to verify**: WPA3-SAE association on the real AP; exact Wi-Fi
  chipset/firmware load (`lspci -nnk`/`dmesg` not captured during bring-up);
  the recovery-key restore path; LAN-side `:8443` isolation from a separate
  LAN host; firmware boot-menu rollback / `next_boot_version: oldest`;
  scheduled maintenance-window update checks and the firmware-dropped Secure
  Boot manual-enrollment path; GPU/Quick Sync transcode.
* **TUI note**: the original N100 image `202612221200` omitted Wi-Fi IPs from
  the TUI `Network configuration` footer (logical `wifi` name vs `wlan0`); the
  host now runs `202612230030` (includes the TUI fix and `patches/0004`).
  Visual confirmation on the console is still user-observable.
