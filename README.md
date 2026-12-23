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
  for wired interfaces upstream. The wireless interfaces are used directly as
  L3 interfaces (no bridge/veth, no MAC renaming, no NAT hacks at the physical
  layer).
* A new optional `wireless` object on `api.SystemNetworkInterface` describes
  `ssid`, `passphrase` and `hidden`; state reporting includes a `wireless`
  object with the kernel interface name, iwd state, SSID and connectivity.
  Logical interface names are decoupled from kernel names.
* `hwaddr: auto` selects the single wireless device on a system, so a seed is
  portable across machines without hard-coding a MAC or predictable interface
  name.
* Wi-Fi credentials can be supplied by a `wifi.yaml` install seed and are
  merged into the network configuration on first boot. After a successful
  apply, credentials are **scrubbed from the installed seed partition**
  (`wifi.yaml` removed and inline passphrases stripped); the Tailscale
  `auth_key` is stripped from `services.yaml` only after the services seed has
  been applied and persisted. iwd profiles live in `/var/lib/iwd` on the
  encrypted system partition (mode 0600) and survive upgrades/cleanup.
* Boot does not fail closed when the access point is temporarily unreachable:
  association/DHCP are retried by iwd/networkd, startup logs a warning and the
  local console/API still come up. When online, normal upstream
  `RequiredForOnline` semantics apply.
* Firewall hardening in nftables: the IncusOS API on TCP 8443 is reachable
  only through `lo`, `_tailscale0`, and the operator-bootstrapped management
  guest on `homelab0` (`10.10.0.2`); DHCP client replies are allowed on the
  baseline input chain, and optional per-interface input rules support
  "accept Tailscale WireGuard / drop everything else from the LAN".
* The base image skips the NVIDIA kernel-module build, Sphinx docs rendering
  and unneeded subimages (base, incus, debug by default) for this Intel-only
  appliance; `build-applications.py` gained an `INCUSOS_IMAGES` filter and the
  Secure Boot variable injection script no longer requires root.
* **Baked primary application:** the signed `incus.raw` sysext is baked into
  the seed-data partition behind the seed tar area (`patches/0003`).
  `incus-osd` installs and verifies it before the startup update check, so
  first boot does not depend on an external update server.
* **Idempotent preseed on app updates:** when a baked application version
  changes, `incus-osd` resets its initialized state and re-applies the
  `incus.yaml` seed. `patches/0004` filters out certificates already present in
  the Incus trust store before applying the preseed, avoiding the boot-time
  `admin` certificate error and the fallback HTTPS listener warning.

Guests are never bridged directly onto Wi-Fi. The topology is:

```text
Wi-Fi AP  ⇄  wlan0 (IncusOS host, iwd L2 + networkd L3)
                  │  host IPv4 forwarding + nftables + Tailscale subnet route
             homelab0  (OpenTofu-managed NAT bridge, 10.10.0.1/24)
              ├── mgmt 10.10.0.2         (LXC: OpenTofu/Ansible/Git)
              ├── update-server 10.10.0.3 (LXC: signed update mirror)
              ├── caddy 10.10.0.10       (LXC: HTTPS ingress + deSEC DNS-01)
              ├── dns 10.10.0.53         (LXC: private tailnet split DNS)
              ├── test-app 10.10.0.60    (LXC: example backend)
              └── hermes 10.10.0.40      (VM: Hermes Agent + SSH/VNC)
Management:  Tailscale host VPN; API :8443 restricted to _tailscale0/lo/homelab0 mgmt
```

See [docs/guests.md](docs/guests.md) and [docs/network.md](docs/network.md)
for the full service catalog and firewall rules. All service guests except
Hermes are unprivileged LXC containers; Caddy runs the pinned deSEC-enabled
native binary as a systemd service inside its container (no nested runtime).

## Repository layout

| Path | Purpose |
|---|---|
| `upstream.lock` | Pinned upstream repository URL + commit (`464517a…`) |
| `versions.lock` | Pinned tool, module, image and builder versions |
| `patches/*.patch` | Locally maintained diffs against the pinned upstream commit |
| `scripts/build.sh` | Clean-checkout, rootless build → raw USB image + GPT ISO |
| `scripts/build_debs.py` | Builds `initrd-utils`/`microcode-metapackage` debs without debhelper |
| `scripts/gpt.py`, `scripts/inject_seed.py` | Rootless GPT conversion, verification and seed injection |
| `scripts/inject_baked_incus.py` | Bakes the signed Incus app into the seed-data partition |
| `scripts/make_seed.py` | Renders base/test/real install seed tar archives |
| `scripts/make_site.py` | Builds deployable site image and separate SEED_DATA USB image |
| `scripts/gen_admin_cert.sh` | Creates the admin client certificate (private key stays in `keys/`) |
| `scripts/build_caddy.sh` | Builds the pinned deSEC-enabled Caddy native binary |
| `scripts/bootstrap.sh` | Operator bootstrap wrapper using OpenTofu + Ansible |
| `scripts/render_config.py` | Renders Tofu vars, Ansible inventory, firewall rules and Caddy routes |
| `scripts/reconcile.py` | Management-guest Git reconciliation timer logic |
| `scripts/health_checks.py` | Management-guest deployment health checks |
| `scripts/test_e2e.py`, `scripts/test_bootstrap_e2e.py`, `scripts/test_real_tailnet_e2e.py`, `scripts/test_tailnet_client.py`, `scripts/prepare_tailnet_target.py` | QEMU install/Wi-Fi, operator-bootstrap/full-deploy plus A/B OS update + rollback via the appliance's own update-server guest, real-tailnet join and tailnet-client DNS/TLS E2E harnesses |
| `scripts/validate_project.sh` | Hardware-free validation entry point |
| `config/homelab.yaml` | Authoritative service catalog |
| `tofu/`, `ansible/`, `applications/` | Service provisioning layer (OpenTofu root, Ansible roles/playbooks, Caddy Containerfile) |
| `test/overlay/` | **Test-only** probe service + mac80211_hwsim/hostapd AP simulator |
| `tests/test_project.py` | Host unit tests (GPT, seed rendering/hygiene) |
| `seed/templates/` | Reference seed YAML files |
| `site.env.example` | Non-secret site settings (hostname, timezone, domain, update URL) |
| `docs/` | Architecture, bootstrap, network, security, provisioning, build, update, test, hardware, troubleshooting, guest docs |
| `keys/` (gitignored) | Personal signing keys, admin client key, public certs |
| `secrets/` (gitignored) | Wi-Fi PSK, Tailscale auth key, deSEC token, etc. |
| `out/` (gitignored) | Build tree, logs, images, seeds, test artifacts |

Upstream files are **never edited in place in this repository**; everything
local is in `patches/` and the project scripts/templates. `scripts/build.sh`
fetches the pinned commit into `out/src/incus-os`, applies the patches and
builds there.

## Quick start

Builder prerequisites (Debian 13, no root required): Python 3.13 + PyYAML,
Git, Go ≥1.26 (tested 1.27.5), mkosi 27.1, OpenSSL, dpkg-deb, mtools, efitools
(`cert-to-efi-sig-list`, `sign-efi-sig-list`), xorriso optional, QEMU, OVMF and
swtpm for tests. See `docs/build.md` and `docs/testing.md` for the reference
builder setup.

```bash
# 1. Validate patches, Go tests, seed hygiene and image structure
bash scripts/validate_project.sh

# 2. Build production image (base, incus, debug, gpu-support subimages; rootless)
bash scripts/build.sh --version 202612211800

# 3. Build test image (adds in-guest probe, hostapd/dnsmasq/iw, hwsim)
bash scripts/build.sh --test --version 202612212000 --skip-apps

# 4. QEMU install/Wi-Fi E2E
python3 scripts/make_seed.py --mode test-wifi --out out/seeds/test-wifi.tar
python3 scripts/test_e2e.py --image out/images/incusos-wifi-<ver>-test.img \
        --seed out/seeds/test-wifi.tar --mode wifi

# 5. Build the Caddy image and run operator bootstrap against a real host
make caddy-binary
make bootstrap HOST=<host-tailnet-ip>
```

The operator bootstrap is described in [docs/bootstrap.md](docs/bootstrap.md).
It creates `homelab0` and the management guest with OpenTofu, initializes the
management guest with Ansible, then deploys and configures all service guests
using the same OpenTofu root and playbooks used by reconciliation.

### Deploying to the N100

1. Put real credentials in `secrets/wifi-ssid`, `secrets/wifi-password`,
   `secrets/tailscale-authkey`, and `secrets/desec-token`; copy
   `site.env.example` to `site.env` and set your hostname, timezone, delegated
   lab domain, update server URL, and ACME mode.
2. Build the production and Caddy images, and publish the signed update mirror
   (`docs/updates.md`).
3. `python3 scripts/make_site.py --mode real --base-version <ver>
   --out-prefix out/deploy/atlas --separate-seed` creates the base image and
   the separate `SEED_DATA` USB image (or omit `--separate-seed` for the
   single-USB flow).
4. Write the image to a USB stick, enable UEFI boot (and Secure Boot setup
   mode/key enrollment where supported), boot the N100 and wait for install.
   First boot brings up Wi-Fi, Tailscale, and the baked Incus and gpu-support
   apps.
5. From a tailnet machine run the operator bootstrap, then retrieve the LUKS
   recovery key from the console and verify the N100 checklist in
   `docs/hardware.md`.

## Current verification status

Authoritative details and evidence are in [docs/testing.md](docs/testing.md)
and [docs/FINAL_REPORT.md](docs/FINAL_REPORT.md). Latest results (2026-12-22:
production image `202612230030`; latest test image `202612221700-test`):

* `scripts/validate_project.sh`: **29 passed, 0 failed** — sequential patch
  application, Go build/unit tests, gofmt, patch assertions (incl. baked
  gpu-support app list and `INCUSOS_SKIP_APPS`), seed hygiene, image
  GPT/raw→ISO parity, baked `incus.raw` + `gpu-support.raw` header checks,
  package manifest checks and UKI signature verification.
* Production image `202612230030` built (base, incus, debug, gpu-support;
  both sysexts baked; NVIDIA userland/kernel modules skipped; includes the
  TUI Wi-Fi IP footer fix and `patches/0004` idempotent seed-preseed
  certificate handling). Signed update mirror published in
  `out/update-mirror` (2.2 GiB per release; now carries `202612222120` and
  `202612230030`; `202612221200` moved to `out/mirror-backup/`). Site image
  switched to Let's Encrypt **production** ACME (`site.env`
  `CADDY_ACME_MODE=production`) and rebuilt for the **single-USB flow** from
  `202612222120`: `out/deploy/atlas.{iso,img}` now contain the embedded
  rendered seed (real Wi-Fi/Tailscale credentials; 0600, treat as a secret),
  with `atlas.seed.tar` and `atlas.sha256` (checksums verified). The site
  image was not rebuilt for `202612230030` because the embedded Tailscale auth
  key was revoked; rebuild it after supplying a fresh key. The earlier
  separate `atlas-seed.img` was removed; `--separate-seed` remains available
  for the two-USB flow. ACME mode is read from `site.env` by `bootstrap.sh` at
  deploy time (the site image itself carries no ACME setting).
* QEMU E2E on `202612221600-test`: wired **PASS 19/19** (2 boots, 173.6 s);
  Wi-Fi **PASS 43/43** (2 boots, 284.6 s; baked app install, association/
  DHCP/DNS/HTTP, firewall isolation, AP outage recovery, seed scrub, reboot
  persistence).
* Bootstrap + A/B OS update + gpu-support + rollback E2E
  (`scripts/test_bootstrap_e2e.py --update-v1 202612221500 --update-v2
  202612221600 --update-mirror out/test-update-mirror`, test images
  `202612221500-test` → `202612221600-test`): **PASS** — core operator
  bootstrap verified, the signed test mirror staged into the appliance's own
  `update-server` guest (18 files, 2.26 GB), the host fetched
  `http://10.10.0.3:8080/os/index.sjson`, then 4 boots ran **97 RESULT lines,
  0 failures** (652.6 s total; update/rollback sequence 250.0 s after staging).
  V1 staged V2 from the guest mirror (`needs_reboot`, alternate UKI, incus +
  gpu-support V2 downloaded), V2 ran with gpu-support V2 active, rollback to
  the V1 backup slot showed `Booted from backup`, reverted gpu-support and
  skipped re-staging the problematic V2, then returned to V2. No helper HTTP
  server runs on the builder for this test.
* Full operator bootstrap on test image `202612221700-test`
  (`scripts/test_bootstrap_e2e.py --full --real-acme`): **PASS in 2037.5 s** —
  six guests Running, real Let's Encrypt staging ACME cert, signed update
  mirror, private DNS incl. `hermes-ssh`/`hermes-vnc`, 39 verification checks
  green including the full Hermes feature set (Chromium + cua-driver,
  `hermes computer-use doctor` ok on the VNC display, headless and headed
  Chromium, webapp sign-in page + `gateway_running=true`/`auth_required=true`,
  SSH from mgmt).
* Real-tailnet modalities (`scripts/test_tailnet_live.py` on the fresh
  full-deploy target): **PASS in 271.8 s** — probe 23 RESULT lines, 0 failures
  (host joined tailnet, advertised `10.10.0.0/24`, `tailscale ping` pong);
  tailnet client 29 checks, 0 failed using `lab.example.com` DNS names:
  `https://hermes.lab.example.com` sign-in page + basic password login +
  `/api/auth/me`/`/api/status`, SSH root + `hermes` at
  `hermes-ssh.lab.example.com`, VNC RFB 3.8 + VncAuth at
  `hermes-vnc.lab.example.com:5900`, staging TLS verified without `-k`
  (`caddy` 200, `test` 200, wildcard 404). Evidence in
  `out/evidence/real-tailnet-*`.
* Physical N100 deployment (2026-12-22): installed on a real N100 mini-PC from
  the single-USB site image (`202612221200` base with real Wi-Fi/Tailscale/deSEC
  seed). Custom Secure Boot keys enrolled (`TestOS` PK/KEK/db verified via
  `/os/1.0/system/security`), `root`/`swap` unlocked via TPM, real Wi-Fi DHCP on
  `wlan0`, Tailscale `atlas` joined with `10.10.0.0/24` approved. Operator
  bootstrap over the tailnet **PASS in 2133 s** (all play recaps 0 failed; six
  guests Running) with production Let's Encrypt wildcard certificate issued by
  deSEC DNS-01; `mgmt` reconciliation **healthy (23/23 health checks)**. A
  tailnet client verified split DNS, `caddy`/`test`/`hermes`/
  `hermes-ssh`/`hermes-vnc` names, production HTTPS, Hermes webapp sign-in +
  basic login + `/api/status`, SSH root/`hermes`, and VNC RFB 3.8 + VncAuth.
  N100 was live-upgraded to `202612222120` on 2026-12-22 via a
  mgmt-triggered OS-only API update check (`auto_reboot`; ~4 min reboot; all six
  guests Running; 23/23 health; HTTPS redirect/SSH/VNC re-verified). Startup
  update checks are skipped (`skip_startup_check: true`) because the
  update-server guest starts after Incus; full update checks via the mgmt API
  then applied and confirmed the pending Secure Boot key updates (DB-3 `db`,
  DBX-4 `dbx`) across two reboots, and the publisher now emits
  `SecureBootKeys_<version>.tar.gz`. Recovery keys were rotated on 2026-12-22
  (new LUKS and ZFS `local` keys stored under `keys/recovery/`, with the
  operator backup archive under `out/backups/`) and
  `encryption_recovery_keys_retrieved` was set to `true`; the reusable
  Tailscale auth key was revoked. Host was live-upgraded again to
  `202612230030` via a full mgmt-triggered update check (reboot ~38 s):
  `patches/0004` makes the seed preseed idempotent, so the version-change boot
  logged `Skipping already trusted preseed certificate`, reported
  `applications/incus` `initialized=true`, and started with no certificate
  error or fallback HTTPS listener; a second reboot confirmed clean logs and
  23/23 health checks.

Still untested on the physical N100: WPA3-SAE, exact chipset/firmware log
capture, LAN-side `:8443` isolation check, recovery-key restore, scheduled
maintenance-window update checks, firmware-dropped Secure Boot manual
enrollment, `next_boot_version: oldest` firmware boot-menu rollback, guest
backups, visual TUI footer confirmation, and Quick Sync/i915 transcode.

## Known limitations and security notes (summary)

* Physical N100 bring-up was validated on 2026-12-22 (boot, Wi-Fi, Secure
  Boot/TPM, bootstrap, production ACME, tailnet modalities); remaining hardware
  follow-ups are listed in `docs/hardware.md` and `docs/FINAL_REPORT.md`.
* A single-USB site image necessarily contains the Wi-Fi PSK and Tailscale
  auth key in plaintext on the seed partition until first boot scrubs them.
  Use the separate `SEED_DATA` USB flow for better hygiene. See
  `docs/security.md` and `docs/provisioning.md`.
* If the N100 firmware cannot enroll custom Secure Boot keys, the install
  requires the upstream `security.missing_secure_boot: true` degraded mode
  (Secure Boot disabled, physical TPM still required); the template is in
  `seed/templates/install-degraded.yaml`.
* OS rollback is manual (boot menu, or `next_boot_version: oldest` if the
  firmware honours it); there is no automatic boot-count rollback with UKI
  profiles. Host A/B rollback does not roll back guest filesystems or
  application data; plan independent guest backups (`docs/updates.md`).
* `gpu-support` ships the open GPU stack and firmware (`linux-firmware-gpu` +
  i915/xe/amdgpu/nouveau/ivpu kernel modules); proprietary NVIDIA userland and
  NVIDIA kernel modules are not built.
* Custom updates require the custom signed update channel (`docs/updates.md`);
  upstream update servers will not verify against a custom-signed image.

## License

This is an unofficial modified build of
[IncusOS](https://github.com/lxc/incus-os) by Linux Containers and contributors
(Apache-2.0). See [NOTICE](NOTICE) for attribution.

Original code, patches, scripts, templates and documentation in this repository
are licensed under **AGPL-3.0-or-later** unless otherwise noted. The patches in
`patches/` apply to Apache-2.0 upstream IncusOS source; upstream portions
remain under Apache-2.0 and both license texts are included in
[LICENSES/](LICENSES/) (`LICENSE` contains the full AGPL-3.0 text). The
combined patched work is distributed under AGPL-3.0-or-later with the
Apache-2.0 notices preserved. Documentation is kept under the same license as
the code to avoid per-file license bookkeeping; see `docs/` for the design and
build details.
