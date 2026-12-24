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
| `mise.toml`, `bin/mise` | Canonical task API and checksum-pinned mise wrapper (self-bootstraps into ignored `.mise/`) |
| `env/toolchain/` | Shared pinned Debian 13 toolchain definition (light container + builder VM) |
| `env/dev/Containerfile` | Rootless Debian 13 dev container image (lint/format/host tests/operator wrappers) |
| `scripts/dev/` | Host-side client tooling: `doctor`, task dispatch, builder lifecycle, cloud-init seed, `secrets:check` |
| `docs/dev-environment.md`, `docs/commands.md` | Fresh-clone quickstart, host prerequisites, builder/secrets docs and command reference |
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

The canonical development workflow uses the pinned mise wrapper
(`./bin/mise`); repository tooling runs inside a rootless Debian 13 dev
container or the ephemeral Debian 13 builder VM, never directly on the host
OS. See [docs/dev-environment.md](docs/dev-environment.md) for host
prerequisites and the fresh-clone quickstart, and
[docs/commands.md](docs/commands.md) for the full command reference.

```bash
./bin/mise run doctor          # capability matrix + exact prerequisite fixes
./bin/mise run lint            # shellcheck/shfmt/ruff/yamllint/ansible-lint/tofu/markdownlint
./bin/mise run test            # scripts/validate_project.sh (patches, Go tests, seeds)
./bin/mise run secrets:check   # validate secrets/keys/site.env presence/format/perms

./bin/mise run builder:create --host <kvm-host> --authorize-host-keys
./bin/mise run build:test-image -- 202612241200
./bin/mise run test:e2e
./bin/mise run build:image -- 202612241200
./bin/mise run build:caddy
./bin/mise run dist:site -- 202612241200
./bin/mise run builder:sync
./bin/mise run builder:destroy
```

The existing Makefile targets remain during the Phase 1 transition; the
underlying build and test scripts are unchanged:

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
and [docs/FINAL_REPORT.md](docs/FINAL_REPORT.md). Latest summary (production
image `202612230030`; latest test image `202612221700-test`):

* `scripts/validate_project.sh`: **29 passed, 0 failed** (patches, Go build and
  unit tests, gofmt, patch assertions, seed hygiene, GPT/raw-ISO parity, baked
  app headers, package manifest and UKI signature checks).
* QEMU E2E: wired **19/19**, Wi-Fi **43/43**; full operator bootstrap PASS
  (2037.5 s, 39 checks); real-tailnet PASS (271.8 s, 29 client checks);
  bootstrap + A/B update + gpu-support + rollback E2E **97 RESULT lines,
  0 failures**.
* Physical N100 deployment verified boot, custom Secure Boot keys, TPM unlock,
  Wi-Fi/Tailscale, production ACME wildcard via deSEC, Hermes SSH/VNC/webapp,
  and live OS upgrades to `202612222120` then `202612230030`.
* Monitoring stack: Prometheus/Grafana/Loki deployed and verified; 45 health
  checks green on the live deployment (updated 2026-12-23).

Still untested on the physical N100: WPA3-SAE, exact chipset/firmware log
capture, recovery-key restore, scheduled maintenance-window update checks,
firmware-dropped Secure Boot manual enrollment, physical `next_boot_version:
oldest` boot-menu rollback, guest backups, visual TUI footer confirmation, and
Quick Sync/i915 transcode.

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
