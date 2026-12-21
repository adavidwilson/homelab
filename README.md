# Wi-Fi-enabled IncusOS appliance

A reproducible, rootless-buildable customisation of upstream
[IncusOS](https://github.com/lxc/incus-os) that makes Wi-Fi a first-class
networking option. The target appliance is an Intel N100 mini-PC with no
Ethernet connection, running Incus and KVM on top of IncusOS's transactional
A/B image, Secure Boot, TPM and API-only management model.

> **Status:** experimental / under construction. See [Current verification
> status](#current-verification-status) for what has actually been tested.

## What changed from upstream

Upstream IncusOS assumes every physical network interface is Ethernet-like.
This project keeps the upstream architecture and adds wireless interfaces with
the smallest practical patch set (`patches/`):

* **iwd** is installed and enabled (`iwd`, `firmware-iwlwifi`,
  `wireless-regdb`), and `/etc/iwd/main.conf` pins
  `EnableNetworkConfiguration=false`.
* **Ownership is split explicitly:** `iwd` performs WPA2/WPA3-Personal
  association and reconnection only. **systemd-networkd** remains the single
  owner of L3 configuration (DHCPv4, static addresses, DNS, routes), exactly as
  it is for wired interfaces upstream. The generated `.network` matcher is
  `PermanentMACAddress=...` and the device is used directly as an L3 interface
  (no bridge/veth, no MAC renaming, no NAT hacks at the physical layer).
* A new optional `wireless` object on `api.SystemNetworkInterface` describes
  `ssid`, `passphrase` and `hidden`; state reporting includes a
  `wireless` object with the kernel interface name, iwd state, SSID and
  connectivity. Logical interface names are decoupled from kernel names.
* `hwaddr: auto` selects the single wireless device on a system, so a seed is
  portable across machines without hard-coding a MAC or predictable interface
  name.
* Wi-Fi credentials can be supplied by a `wifi.yaml` install seed and are
  merged into the network configuration on first boot. After a successful
  apply, the credentials are **scrubbed from the installed seed partition**
  (`wifi.yaml` removed, inline passphrases stripped from `network.yaml`, and
  the one-time Tailscale `auth_key` stripped from `services.yaml`).
  iwd profiles live in `/var/lib/iwd` on the encrypted system partition (mode
  0600) and are preserved across upgrades/cleanup.
* Boot does not fail closed when the access point is temporarily unreachable:
  association/DHCP are retried by iwd/networkd, startup logs a warning and the
  local console/API still come up. When online, normal upstream
  `RequiredForOnline` semantics apply.
* Firewall hardening in nftables: the IncusOS API on TCP 8443 is reachable
  only through `lo`/`tailscale0`, DHCP client replies are allowed on the
  baseline input chain, and optional per-interface input rules support
  "accept Tailscale WireGuard / drop everything else from the LAN".
* The base image skips the NVIDIA kernel-module build, Sphinx docs rendering
  and unneeded subimages (base, incus, debug by default) for this Intel-only
  appliance; `build-applications.py` gained an `INCUSOS_IMAGES` filter and the
  Secure Boot variable injection script no longer requires root.

Guests are never bridged directly onto Wi-Fi. The topology is:

```
Wi-Fi AP  ⇄  wlan0 (IncusOS host, iwd L2 + networkd L3)
                  │  host IPv4 forwarding + nftables masquerade + input firewall
             incusbr0  (Incus-managed NAT bridge, default profile)
              ├── system containers / VMs (10.x.x.x, DHCP + DNS from Incus)
              └── Hermes VM (SSH + VNC, persistent disk, Tailscale guest)
Management:  Tailscale only (host API :8443 restricted to tailscale0/lo)
```

See [docs/network.md](docs/network.md) for details and firewall rules.

## Repository layout

| Path | Purpose |
|---|---|
| `upstream.lock` | Pinned upstream repository URL + commit (`464517a…`) |
| `patches/*.patch` | Locally maintained diffs against the pinned upstream commit |
| `scripts/build.sh` | Clean-checkout, rootless build → raw USB image + GPT ISO |
| `scripts/build_debs.py` | Builds `initrd-utils`/`microcode-metapackage` debs without debhelper |
| `scripts/gpt.py`, `scripts/inject_seed.py` | Rootless GPT conversion, verification and seed injection |
| `scripts/make_seed.py` | Renders base/test/real install seed tar archives |
| `scripts/gen_admin_cert.sh` | Creates the admin client certificate (private key stays in `keys/`) |
| `scripts/make_site.py` | Builds deployable site image and separate SEED_DATA USB image |
| `scripts/test_e2e.py` | QEMU/OVMF/swtpm end-to-end install/boot/Wi-Fi/guest tests |
| `scripts/validate_project.sh` | Hardware-free validation entry point |
| `scripts/notify.py` | ntfy progress notifier (reads `secrets/ntfy-topic`, never prints it) |
| `test/overlay/` | **Test-only** probe service + mac80211_hwsim/hostapd AP simulator |
| `tests/test_project.py` | Host unit tests (GPT, seed rendering/hygiene) |
| `seed/` | Placeholder for site-specific rendered seeds (generated to `out/`) |
| `site.env.example` | Non-secret site settings (hostname, timezone, domain, update URL) |
| `docs/` | Architecture, network, security, provisioning, build, update, test, hardware, troubleshooting, guest docs |
| `keys/` (gitignored) | Personal signing keys, admin client key, public certs |
| `secrets/` (gitignored) | Wi-Fi PSK, Tailscale auth key, ntfy topic, etc. |
| `out/` (gitignored) | Build tree, logs, images, seeds, test artifacts |

Upstream files are **never edited in place in this repository**; everything
local is in `patches/` and the project scripts/templates. `scripts/build.sh`
fetches the pinned commit into `out/src/incus-os`, applies the patches and
builds there.

## Quick start

Builder prerequisites (Debian 13, no root required): Python 3.13 + PyYAML,
Git, Go ≥1.26 (tested 1.27.5), mkosi 27.1, OpenSSL, dpkg-deb, mtools,
efitools (`cert-to-efi-sig-list`, `sign-efi-sig-list`), xorriso optional, QEMU
+ OVMF + swtpm for tests. The test environment used here had mkosi 27.1
installed from the upstream `v27.1` git tag, Go 1.27.5 in `~/.local/go`, and
mtools/efitools/swtpm/sbsigntool unpacked into `~/.local/tools/usr/bin`
(see `docs/build.md` and `docs/testing.md`).

```bash
# 1. Validate patches, Go tests, seed hygiene and image structure (no hardware)
bash scripts/validate_project.sh

# 2. Build production image (base, incus, debug subimages; rootless)
bash scripts/build.sh --version 202612211627

# 3. Build test image (adds in-guest probe, hostapd/dnsmasq/iw, hwsim)
bash scripts/build.sh --test --version 202612211627 --skip-apps

# 4. QEMU end-to-end tests (install → first boot → Wi-Fi → guests → reboot)
python3 scripts/make_seed.py --mode test-wired --out out/seeds/test-wired.tar
python3 scripts/test_e2e.py --image out/images/incusos-wifi-<ver>-test.img \
        --seed out/seeds/test-wired.tar --mode wired
python3 scripts/make_seed.py --mode test-wifi --out out/seeds/test-wifi.tar
python3 scripts/test_e2e.py --image out/images/incusos-wifi-<ver>-test.img \
        --seed out/seeds/test-wifi.tar --mode wifi
```

### Deploying to the N100

1. Put real credentials in `secrets/wifi-ssid`, `secrets/wifi-password`,
   `secrets/tailscale-authkey`; copy `site.env.example` to `site.env` and set
   your hostname, timezone, delegated lab domain and update server URL.
2. `python3 scripts/make_seed.py --mode real --out out/seeds/site.tar`
   (`--allow-placeholder` is required if the secret files still contain
   obvious placeholders; the resulting image will not connect to a real AP).
3. `python3 scripts/make_site.py --mode real --base-version <ver> --out-prefix out/deploy/atlas`
   creates `out/deploy/atlas.iso` / `.img` (site seed embedded) and
   `out/deploy/atlas-seed.img` (a small FAT image labelled `SEED_DATA` for the
   safer two-USB flow).
4. Write the image to a USB stick (`dd`), enable UEFI boot (and, where the
   firmware supports it, Secure Boot setup mode/key enrollment), boot the
   N100 from USB and leave it. The installer uses `force_reboot: true` and
   installs unattended from the seed; first boot configures Wi-Fi, the
   Incus network and starts the Incus app. See `docs/provisioning.md` for the
   exact manual firmware steps and security trade-offs.

## Current verification status

Authoritative details and evidence are in [docs/testing.md](docs/testing.md)
and [docs/FINAL_REPORT.md](docs/FINAL_REPORT.md). Summary of the latest runs:

* `scripts/validate_project.sh`: patch application from the pinned upstream
  commit, Go build/unit tests (network/seed/nftables/rest/api plus new
  wireless, iwd-profile, iwctl-parsing, seed-scrub/tar-helper tests), host
  Python unit tests, seed hygiene and GPT/raw→ISO checks pass.
* Clean rootless production build via `scripts/build.sh --version 202612211750`
  succeeds from a fresh checkout (`out/logs/`).
* **QEMU E2E wired** (test image `202612211631-test`): PASS — 19/19 checks,
  2 boots, 0 failures. Secure Boot keys auto-enrolled and Secure Boot enabled,
  TPM 2.0 (swtpm) + LUKS, unattended USB→NVMe install, DHCP/DNS/HTTP,
  firewall management-port restriction, Incus app installed from the custom
  signed update mirror, container DHCP/DNS/NAT/HTTP on `incusbr0`, reboot
  persistence, clean poweroff.
* **QEMU E2E Wi-Fi** (test image `202612211739-test`, seed `test-wifi`,
  WPA2-PSK): PASS — 43/43 checks, 2 boots, 0 failures. Association/SSID via
  API state, DHCPv4/route/DNS/HTTP on `wlan0`, firewall + LAN `:8443` block,
  AP outage recovery, seed credential scrub, iwd profile 0600, signed app
  install, container NAT/DNS/HTTP through Wi-Fi, reboot persistence.
* Update mirror: `index.sjson` S/MIME verifies against the embedded root CA
  and the guest installed the `incus` application from the mirror.

Not yet tested on the physical N100 (Wi-Fi chipset/firmware, firmware Secure
Boot key enrollment, physical TPM, Quick Sync, USB boot), WPA3-SAE E2E, full
OS A/B update/rollback, real Tailscale join, or guest provisioning automation
(Hermes VM/Caddy). See `docs/FINAL_REPORT.md` for the complete list.

## Known limitations and security notes (summary)

* Hardware-specific validation on the actual N100 (Wi-Fi chipset firmware,
  firmware Secure Boot key enrollment, TPM 2.0/PTT) has **not** been performed;
  see `docs/hardware.md`.
* A single-USB site image necessarily contains the Wi-Fi PSK and Tailscale
  auth key in plaintext on the seed partition until first boot scrubs them.
  Use the separate `SEED_DATA` USB flow (`scripts/make_site.py --seed-usb`) or
  a pre-provisioned encrypted seed to avoid keeping credentials on the install
  media. See `docs/security.md` and `docs/provisioning.md`.
* If the N100 firmware cannot enroll custom Secure Boot keys, the install
  requires the upstream `security.missing_secure_boot: true` degraded mode
  (Secure Boot disabled, physical TPM still required) — the template is
  provided in `seed/templates/`; the default real seed keeps full Secure Boot
  requirements.
* Rollback of the host A/B system does not roll back guest filesystems or
  application data. Independent guest backups are future work
  (`docs/updates.md`).
* Custom updates require running the custom update channel with the personal
  update CA/keys (`docs/updates.md`); upstream update servers will not verify
  against a custom-signed image.
