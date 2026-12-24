# Security model

IncusOS's appliance security model is preserved; this document separates what
stays intact, what this project modifies, what cannot be preserved, and how
credentials and signing keys are handled.

## Upstream guarantees that remain intact

| Property | Status |
|---|---|
| UEFI Secure Boot for UKIs/systemd-boot | Preserved. The image is signed with a personal key chain generated from upstream's `scripts/test/generate-test-certificates.sh`; public certificates are embedded in the image, private keys stay only in `keys/incusos/` (gitignored, mode 0700/0600). systemd-boot auto-enrolls keys from `\loader\keys\auto` in firmware Setup Mode. QEMU E2E boots with OVMF Secure Boot enabled and verifies the UKI signature/auto-enrollment path. |
| TPM 2.0 measured boot + PCR-sealed LUKS root | Preserved. QEMU E2E uses swtpm TPM 2.0; first boot generates a LUKS recovery key and upgrades TPM PCR bindings as upstream does. |
| Disk encryption of root/system state | Preserved. `/var/lib/incus-os/state.txt` (network config including SSID/passphrase), `/var/lib/iwd` profiles and Tailscale state live on the encrypted root partition. |
| dm-verity / signed usr image, A/B updates | Preserved; root cause and update verification code untouched. |
| mTLS Incus/IncusOS API, API-only management | Preserved; no host SSH added. `incus.yaml` seed adds only our admin client certificate to Incus trust. |
| Transactional updates and rollback | Preserved (custom channel described in `docs/updates.md`). |

## Features that required modification or addition

- **Wireless network management** (`iwd` + networkd split). Added attack
  surface: the iwd daemon (Debian 13 package), `firmware-iwlwifi` and
  `wireless-regdb`. iwd profiles are written mode 0600 into `/var/lib/iwd`
  (encrypted root), owned by root, and preserved across root cleanup/updates.
  Wi-Fi credentials also exist in the encrypted state file because IncusOS
  config is the source of truth.
- **Firewall hardening**: port 8443 (Incus API + IncusOS API + UI) is dropped
  on every interface except `lo`, `_tailscale0`, and the single
  operator-bootstrapped management guest (`iifname homelab0 ip saddr 10.10.0.2
  tcp dport 8443 accept`). The LAN and all other guest bridges stay dropped.
  DHCPv4/v6 client replies are accepted in the input baseline; per-interface
  `wlan0` rules accept only UDP 41641 (Tailscale WireGuard, authenticated) and
  drop everything else from the LAN. (Patch 0003 repeats the management accept
  rule already added by patch 0001; the duplicate is harmless but redundant —
  see `docs/architecture.md`.)
- **Seed Wi-Fi/Tailscale provisioning**: `wifi.yaml` and `services.yaml` may
  carry credentials in the install seed. On a successful first-boot apply,
  `ScrubWifiSeed` removes `wifi.yaml` and strips `passphrase` from `network.*`
  on the installed seed partition; `ScrubServicesSeed` strips `auth_key` from
  `services.*` only after the services seed has been applied and persisted.
  This leaves no plaintext Wi-Fi PSK or Tailscale auth key in the unencrypted
  partition. The 2 GiB seed-data partition also holds the baked signed `incus`
  and `gpu-support` applications (no secrets); the seed tar credentials are
  plaintext for the first boot after apply — see "Credential exposure" below.

## What cannot be preserved / is weaker than upstream

- **Custom update trust root**: because the embedded root/update certificates
  are replaced with our personal chain (upstream production CAs are not
  available), upstream update servers cannot be trusted. The appliance must
  use the custom signed update mirror (`provider.yaml` `server_url` +
  `update_ca`). To avoid a first-boot dependency on that mirror, the build
  bakes the signed `incus` and `gpu-support` application sysexts into the
  seed-data partition behind the seed tar area; `incus-osd` installs them
  before the startup update check. There is no way to trust both upstream and
  our images without upstream signing keys.
- **Secure Boot on restrictive firmware**: some N100 firmware does not expose
  Setup Mode/custom key enrollment. If the N100 cannot enroll our keys,
  upstream's supported degraded mode (`security.missing_secure_boot: true` in
  `install.yaml`; Secure Boot disabled but physical TPM required) is the only
  path; it weakens Secure Boot but keeps TPM-sealed encryption. This is a
  manual hardware provisioning decision and is not the default real seed
  (`seed/templates/install-degraded.yaml` is provided).
- **Test-only overlay**: QEMU test images include hostapd/dnsmasq/mac80211_hwsim
  and a root probe service. They are not in production images (validated by
  manifest absence checks); do not deploy test images.
- **Guest data not rolled back by host rollback**: upstream A/B rollback only
  covers the host OS. Guest disks/databases are outside that boundary; plan
  independent guest backups.

## Credential exposure and provisioning options

1. **One-USB site image** (`./bin/mise run dist:site -- <VER> --single-usb`):
   the seed partition contains `wifi.yaml` PSK and the `services.yaml`
   Tailscale auth key in plaintext. Anyone with the USB image or the installed
   disk's seed partition before first-boot scrub can read them. Treat the site
   image and its `.seed.tar` as secrets; use a Tailscale auth key you can
   rotate/revoke after install (a reusable key is fine, revoke it once the
   appliance has joined) and rotate the Wi-Fi PSK if media is lost. First boot
   scrubs the **installed disk's** seed partition; the original image/USB still
   contains the credentials until overwritten/destroyed.
2. **Two-USB flow** (`dist:site -- <VER>`, the default, implemented with
   `scripts/make_site.py --separate-seed`): public base image (empty seed tar
   area, no secrets; contains only the baked signed `incus` and `gpu-support`
   artifacts/header) plus a small FAT image labelled `SEED_DATA` holding the
   rendered seed files. Keep the seed USB separate; remove it after install
   (IncusOS copies the files to the target seed partition during install, then
   scrubs the target on first boot). The base image is safe to distribute.
3. **Safer future option**: provisioning over the tailnet/serial rather than a
   seed is not implemented. The base image + external `SEED_DATA` flow is the
   recommended balance today.
4. Secrets are never logged: code paths log SSIDs/interface state but not
   passphrases/auth keys; seed scrub tests and the in-guest probe check that
   test credentials do not appear in `journalctl -u incus-osd` output and are
   removed from the seed tar. `scripts/notify.py` never prints the ntfy topic.
   Recovery-key material follows the handling rules below.

## Management access and least privilege

- No host SSH; IncusOS remains API/console only. API 8443 is restricted by
  nftables to `lo`, `_tailscale0`, and the management guest at `10.10.0.2` on
  `homelab0` (LAN and all other guest bridges dropped). Tailscale's own
  connection to `localhost:8443` is loopback and allowed.
- Tailscale is seeded with an auth key (revoke/rotate after join), fixed port
  41641, `advertised_routes: 10.10.0.0/24` (approve the route in the tailnet
  console), `accept_routes: false` and `accept_dns: false`. Tailscale's
  default subnet-router SNAT rewrites tailnet client source addresses to the
  host's `homelab0` address `10.10.0.1`; guest firewalls allow that address
  and the original `100.64.0.0/10` range for Caddy, DNS and Hermes ports.
- The admin client certificate (`keys/admin-client.crt` public part embedded
  in the `incus.yaml` seed preseed; private key stays in `keys/`) is the
  least-privilege management credential; rotate by removing the certificate in
  Incus and regenerating.
- `mgmt`, `update-server`, `caddy`, `dns`, `monitoring` and `test-app` are
  unprivileged Incus containers; Hermes is the only VM and gets its own disk.
  Each guest has a default-deny nftables input policy generated from the
  catalog; `mgmt` is the only guest allowed to reach the host Incus API
  (TCP 8443) directly, and accepts deploy SSH only from the Hermes VM
  (`10.10.0.40`).
- The deSEC token exists only in the operator's gitignored `secrets/` checkout
  and on `mgmt` (`/srv/homelab/secrets/desec-token`, root-owned 0600) and the
  Caddy guest (`/etc/caddy/desec.env`, root-owned 0600, loaded by systemd); it
  is never in images or seed files. The monitoring
  metrics client certificate private key stays inside the monitoring guest;
  the Grafana admin password is generated inside that guest at
  `/etc/grafana/admin-password` (0600 root). The Hermes VM has no Incus client
  certificate and no Wi-Fi/Tailscale/deSEC/signing secrets; it reaches
  management only over `homelab0` as the unprivileged `deploy` user.

## Signing and key management

- `keys/incusos/` holds the generated personal chain: Secure Boot PK/KEK/DB
  keys, root CA, update CA, SSL/verity signing certs. It is created on first
  build from upstream's test-script layout and reused on subsequent builds.
  **Back this directory up offline**; losing it prevents building updates that
  existing appliances trust, and it must never be placed in Git, images or
  shared artifacts.
- `keys/update-ca.crt` is the public update CA (update-E1) used in seeds;
  `provider.yaml` also pins it as `update_ca`.
- Public certificates embedded in the image (`mkosi.der`,
  `/usr/lib/verity.d/secureboot-DB-*.crt`, `incus-osd/certs`) are validation
  inputs; private keys are never embedded. Validation verifies the UKI against
  `keys/mkosi.crt` with `sbverify` when available.
- Real Secure Boot enrollment: boot the install USB once with firmware in Setup
  Mode (clear/restore factory keys, Secure Boot in setup/custom-key mode); the
  signed systemd-boot enrolls the keys and reboots. On firmware without custom
  keys, use the degraded seed and disable Secure Boot; TPM 2.0 must be enabled
  (Intel PTT on the N100; no dTPM needed).
- Signed Secure Boot key updates are published as gzip-compressed tarballs and
  applied one variable per boot with TPM PCR7 binding (see `docs/updates.md`).
  Verify the published chain and keep `keys/incusos/` offline.

## Recovery-key handling

The IncusOS security API returns live LUKS recovery keys, ZFS pool keys and
drive keys alongside non-secret certificate fields. Never dump, log or paste
the raw JSON response, and never include it in chat or a backup archive shared
with others. Retrieve keys through the console/API into a protected offline
location (mode 0600 under `keys/recovery/` or an encrypted offline copy), read
only allow-listed non-secret fields for verification, and mark the key
retrieved only after the offline copy exists. If a key was exposed, rotate it
via the IncusOS security API (new LUKS recovery key enrolled before old slots
are wiped) and the signed-script ZFS `change-key` path, then verify after a
reboot.
