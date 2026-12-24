# Hardware compatibility and target notes (Intel N100)

Target: Intel N100 mini-PC (e.g. Beelink S12 Pro class), 16 GB RAM, 512 GB
NVMe SSD, UEFI, TPM 2.0 (Intel PTT), Wi-Fi only, Intel Quick Sync (iGPU).
Other hardware-specific items are vendor/variant-dependent; treat the notes as
expectations and checks for your unit. Dated bring-up results are recorded in
`docs/history.md`.

## Wi-Fi chipset

- Common N100 mini-PC Wi-Fi modules are Intel CNVi/AX101/AX201/AX211 (or
  MediaTek/Realtek in some variants).
  - Intel AX101/AX201/AX211 use `iwlwifi`; the image includes
    `firmware-iwlwifi`, the `iwlwifi` module from the kernel and
    `wireless-regdb` for regulatory domains. Firmware files (`iwlwifi-*.ucode`)
    are installed in `/usr/lib/firmware`; the module loads via PCI modalias.
  - The exact chip ID must exist in the `firmware-iwlwifi` package version used
    by the build. If `dmesg` reports "no suitable firmware found", check
    `lspci -nnk` and whether the firmware file is present; update the package
    in a rebuild or add the vendor ucode via a custom mkosi extra.
  - Some S12 Pro boards ship Realtek RTL8821CE/8852BE or MediaTek MT7921
    instead. Those need their respective firmware packages (and possibly
    `rtw88`/`rtw89`/`mt7921e` modules present in the kernel), which are not
    included by default. Check `lspci -nnk` before building.
- **WPA3-SAE**: iwd supports WPA3-Personal when the driver/device supports
  SAE. QEMU mac80211_hwsim E2E includes a WPA3 mode via `TEST_AP_SAE=1`; real
  hardware SAE support must be verified on the N100.
- **Regulatory domain**: `wireless-regdb` is installed and iwd uses the kernel
  reg domain. If the AP channel is not allowed by the default world domain,
  set the regulatory domain explicitly (for example `iw reg set <CC>` in a
  custom unit or through firmware); this is not automated.
- **No Wi-Fi bridging**: the appliance intentionally does not bridge guests
  onto Wi-Fi (`docs/architecture.md`); any client-mode Wi-Fi adapter that
  supports station mode can work.

## Firmware, Secure Boot, TPM

- Enable **UEFI** boot (no CSM), **Intel PTT / TPM 2.0**, and **Secure Boot**.
- For custom Secure Boot keys, firmware must support **Setup Mode** (clearing
  PK / loading setup mode). systemd-boot auto-enrolls our keys from
  `\loader\keys\auto` on first boot. Many mini-PC firmwares do not expose
  custom key enrollment; the signed UKIs will then not boot with Secure Boot
  enabled (our keys are not Microsoft-signed). Options:
  1. Disable Secure Boot and install with
     `seed/templates/install-degraded.yaml` (`security.missing_secure_boot:
     true`), keeping TPM 2.0/LUKS sealing. This weakens boot integrity
     protection and must be an explicit decision.
  2. If firmware has a restore-factory-keys/setup-mode UI accepting `.auth`
     files, enroll the generated `keys/incusos/certs/efi/updates/*.auth` files
     manually via firmware UI or `KeyTool`/`efi-updatevar` from a rescue shell.
- TPM measured-boot PCR policy assumes firmware updates do not change
  measurements; after a BIOS update the LUKS recovery key will be required.
  Retrieve the auto-generated recovery key from the IncusOS console/security
  API on first boot and store it offline (handle it as described in
  `docs/security.md`).
- OVMF QEMU tests prove the auto-enrollment + TPM + LUKS + signature flow in
  virtual firmware; physical TPM sealing and firmware behavior remain manual,
  vendor-specific steps.

## Storage

- Target selector in the real seed: `bus: nvme`, `min_size: 50GiB`; a 512 GB
  NVMe is detected as `/dev/nvme0n1` and must be the only matching target.
  Install wipes existing partition tables on the selected disk (upstream
  `force_install` is not set by default; if a GPT already exists the installer
  refuses unless configured).
- Install creates the upstream partition layout (ESP 2 GiB, seed-data 2 GiB
  with baked Incus/gpu-support applications behind the seed tar, verity/usr
  slots, encrypted root, `_empty` scratch partitions for A/B repartitioning).
  Incus `apply_defaults` creates storage pool `local` (ZFS on the encrypted
  partition); the service layer uses the OpenTofu-managed `homelab0` bridge.

## Graphics / Quick Sync

- The base image has the i915 kernel module and core firmware. The upstream
  **gpu-support application** is built and baked by default: its sysext ships
  `linux-firmware-gpu` plus the base image's GPU kernel modules (i915, xe,
  amdgpu, nouveau, ivpu), which the base finalize step splits into
  `base-gpu-modules`. The proprietary NVIDIA userland (`nvidia-driver`) and
  `nvidia-open-gpu-kernel-modules` are deliberately skipped
  (`INCUSOS_SKIP_APPS`), as is the NVIDIA kernel-module build; the target is
  Intel-only.
- On first boot `incus-osd` installs the baked gpu-support sysext alongside
  `incus.raw`; the bundle is version-tied to the IncusOS release (updated with
  OS updates and reverted when booting the backup slot).
- For a Jellyfin/Quick Sync container, pass `/dev/dri` into the guest (Incus
  GPU/VFIO device) and install the guest's i915 userland (for example
  `intel-media-va-driver`); transcoding then uses the GuC/HuC firmware supplied
  by gpu-support.

## USB installation media

- Write `.img` with `dd` (`bs=4M conv=fsync`). `.iso` is a GPT disk image with
  2048-byte logical sectors, suitable for virtual CD-ROM/ISO boot or USB tools
  that write it as a disk image — it is not an ISO9660 filesystem.
- If firmware cannot boot a 2048-byte-sector GPT image from USB, use the
  `.img` (512-byte sectors) variant.
- Real firmware boot order/USB enumeration differs by vendor; select the USB
  device in the one-time boot menu if needed.

## Physical validation status

Validated on a physical N100 mini-PC on 2026-12-22: UEFI/USB boot and
unattended install, custom Secure Boot key enrollment, TPM-sealed root/swap,
WPA2-class Wi-Fi association with DHCP, Tailscale join with advertised
`10.10.0.0/24`, operator bootstrap, production ACME via deSEC DNS-01,
tailnet modalities (DNS, webapp sign-in, SSH, VNC), live OS upgrade and Secure
Boot key updates. The dated log is in `docs/history.md`. That bring-up used six
guests; the current catalog adds the `monitoring` guest (`10.10.0.20`).

Still to verify on the physical N100:

- the current seven-guest configuration including the `monitoring` guest (the
  recorded bring-up used six guests);
- WPA3-SAE association on the real AP;
- exact Wi-Fi chipset/firmware load (`lspci -nnk`/`dmesg` capture);
- LAN-side `:8443` isolation from a separate LAN host;
- recovery-key restore path;
- firmware boot-menu rollback / `next_boot_version: oldest`;
- scheduled maintenance-window update checks and the firmware-dropped Secure
  Boot manual-enrollment fallback;
- visual confirmation of the TUI Wi-Fi footer fix on the console;
- GPU/Quick Sync transcode, long-run stability and power.
