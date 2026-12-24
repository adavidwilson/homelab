# Wi-Fi-enabled IncusOS appliance

A reproducible, rootless-buildable customization of upstream
[IncusOS](https://github.com/lxc/incus-os) that makes Wi-Fi a first-class
networking option. The target is an Intel N100 mini-PC with no Ethernet
connection, running Incus and KVM on IncusOS's transactional A/B image, Secure
Boot, TPM and API-only management model.

> **Status:** reference/experimental implementation. See
> [Current verification status](#current-verification-status),
> [docs/testing.md](docs/testing.md) and [docs/history.md](docs/history.md) for
> what has been tested and what remains unverified.

## Architecture at a glance

Upstream IncusOS assumes every physical interface is Ethernet-like. This
project keeps the upstream architecture and adds wireless interfaces with the
smallest practical patch set (`patches/`):

- **iwd owns L2, systemd-networkd owns L3.** iwd performs WPA2/WPA3-Personal
  association and reconnection only (`EnableNetworkConfiguration=false`);
  networkd remains the single owner of DHCP/static addresses, routes, DNS and
  NTP, exactly as for wired interfaces. Wi-Fi interfaces are used directly as
  L3 interfaces — no bridge, veth, MAC rename or physical-layer NAT.
- A `wireless` object (`ssid`, `passphrase`, `hidden`) and `hwaddr: auto`
  make seeds portable; wireless state is reported through the IncusOS API and
  TUI footer. Wi-Fi credentials can arrive in `wifi.yaml` and are merged on
  first boot, then scrubbed from the unencrypted seed partition (Tailscale
  `auth_key` is scrubbed only after services are applied and persisted).
- Boot does not fail closed when the AP is unreachable: iwd/networkd retry in
  the background while the local console/API and Incus come up.
- Guests are never bridged onto Wi-Fi (802.11 3-address limit). The host
  advertises `10.10.0.0/24` as a Tailscale subnet route over a NAT bridge
  (`homelab0`).
- The firewall drops the management API (`8443`) everywhere except loopback,
  `_tailscale0` and the management guest (`10.10.0.2`); baseline DHCP replies
  are accepted and `wlan0` accepts only Tailscale WireGuard (UDP 41641) from
  the LAN.
- The base image skips NVIDIA kernel modules, Sphinx docs and unused
  subimages. The signed `incus.raw` and `gpu-support.raw` sysexts are baked
  into seed-data so first boot does not need an update server; patch `0004`
  makes the seed preseed idempotent across baked-app version changes.

```text
Wi-Fi AP  ⇄  wlan0 (IncusOS host, iwd L2 + networkd L3)
                  │  host IPv4 forwarding + nftables + Tailscale subnet route
             homelab0  (OpenTofu-managed NAT bridge, 10.10.0.1/24)
              ├── mgmt 10.10.0.2          (LXC: OpenTofu/Ansible/Git/reconcile)
              ├── update-server 10.10.0.3 (LXC: signed update mirror)
              ├── caddy 10.10.0.10        (LXC: HTTPS ingress + deSEC DNS-01)
              ├── monitoring 10.10.0.20   (LXC: Prometheus/Grafana/Loki)
              ├── hermes 10.10.0.40       (VM: Hermes Agent + SSH/VNC)
              ├── dns 10.10.0.53          (LXC: private tailnet split DNS)
              └── test-app 10.10.0.60     (LXC: example backend)
Management: Tailscale host VPN; API :8443 restricted to _tailscale0/lo/homelab0 mgmt
```

`config/homelab.yaml` is the authoritative service catalog; `scripts/render_config.py`
derives OpenTofu variables, the Ansible inventory, per-guest firewall rules,
Caddy routes and private DNS records from it. Every guest except Hermes is an
unprivileged LXC container; Caddy runs the pinned deSEC-enabled native binary
as a systemd service inside its container (no nested runtime).

### Major architectural decisions

1. **NAT bridge, not Wi-Fi bridging** — standard 802.11 client mode cannot
   carry guest MACs; `homelab0` NAT plus a host Tailscale subnet router gives
   guests stable addresses and tailnet reachability.
2. **Explicit layer ownership** — iwd for association, networkd for L3,
   nftables for filtering, Incus/OpenTofu for the guest bridge.
3. **Service catalog as single source of truth** — guests, addresses,
   resources, HTTP routes and DNS records live in `config/homelab.yaml`;
   documentation explains and references it instead of duplicating values.
4. **Operator bootstrap then scheduled reconciliation** — `scripts/bootstrap.sh`
   creates `homelab0`/`mgmt` and deploys guests once; `mgmt` runs a 15-minute
   Git reconcile loop with scoped Ansible, per-commit approvals, snapshot and
   rollback helpers.
5. **Custom signed update channel** — personal keys replace upstream
   trust roots; baked apps avoid a first-boot provider dependency, and A/B
   rollback is manual (see `docs/updates.md`).
6. **Minimal host, unprivileged services** — TLS/DNS/monitoring/management are
   guests; only the Hermes desktop workload is a VM. Private lab DNS is
   tailnet-only with no public A records.

See [docs/architecture.md](docs/architecture.md) for the authority model,
upstream analysis, full patch descriptions, guest catalog, firewall table and
runtime details.

## Repository layout

| Path | Purpose |
|---|---|
| `upstream.lock`, `versions.lock` | Pinned upstream commit and tool/module/image versions |
| `config/homelab.yaml` | Authoritative guest, HTTP-service and DNS-record catalog |
| `patches/*.patch` | Local diffs against the pinned upstream IncusOS commit |
| `scripts/build.sh`, `scripts/build_debs.py`, `scripts/gpt.py`, `scripts/make_seed.py`, `scripts/inject_baked_incus.py`, `scripts/make_site.py` | Rootless image build, seed rendering/injection, baked-app and site-image tooling |
| `scripts/publish_update.py` | Signed update mirror publisher (including Secure Boot key updates) |
| `scripts/bootstrap.sh`, `scripts/render_config.py` | Operator bootstrap wrapper and catalog renderer |
| `scripts/reconcile.py`, `scripts/health_checks.py`, `scripts/homelab_approve.py`, `mgmt/` | Management-guest reconciliation loop, health checks, approvals and setup bundle |
| `scripts/gen_admin_cert.sh`, `scripts/build_caddy.sh`, `applications/caddy/` | Admin client certificate and pinned deSEC-enabled Caddy build |
| `scripts/test_*.py`, `scripts/prepare_tailnet_target.py`, `test/overlay/` | QEMU install/Wi-Fi, bootstrap/update, real-tailnet and client test harnesses; test-only probe/AP overlay |
| `scripts/validate_project.sh`, `tests/` | Hardware-free validation entry point and Python unit tests |
| `mise.toml`, `bin/mise`, `scripts/dev/`, `env/`, `docs/development.md`, `docs/tasks.md` | Canonical mise task API, pinned toolchain, dev container/builder lifecycle, host tooling and generated task index |
| `tofu/`, `ansible/`, `seed/templates/`, `site.env.example` | Provisioning layer, Ansible roles/playbooks, seed templates and non-secret site settings |
| `docs/` | Architecture, provisioning, operations, updates, security, testing, hardware, troubleshooting, development and history |
| `keys/`, `secrets/`, `out/` (gitignored) | Personal signing/admin keys, credentials, build/test artifacts |

Upstream files are never edited in place; `scripts/build.sh` fetches the
pinned commit into `out/src/incus-os`, applies the patches and builds there.

## Quick start

The canonical workflow uses the pinned `./bin/mise` wrapper; repository
tooling runs in a rootless Debian 13 dev container or the ephemeral Debian 13
builder VM, never directly on the host OS. See
[docs/development.md](docs/development.md) for host prerequisites, the
dedicated least-privilege builder-host setup, secrets validation and the full
command reference; `./bin/mise run <task> --help` gives per-task options and
[docs/tasks.md](docs/tasks.md) is the generated task index.

```bash
./bin/mise run doctor          # capability matrix + exact prerequisite fixes
./bin/mise run env:build       # build the light dev container image
./bin/mise run lint            # shellcheck/shfmt/ruff/yamllint/ansible-lint/tofu/markdownlint
./bin/mise run test            # scripts/validate_project.sh (patches, Go tests, seeds, docs)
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

`docs/build.md` describes the image build, patch and signing-key workflow.

## Installation and deployment

Full installation, seed modes, site environment, USB flows and operator
bootstrap are in [docs/provisioning.md](docs/provisioning.md). High-level N100
flow:

1. Put real credentials in `secrets/wifi-ssid`, `secrets/wifi-password`,
   `secrets/tailscale-authkey`, `secrets/desec-token`; copy
   `site.env.example` to `site.env` and set hostname, timezone, delegated lab
   domain, update URL, ACME mode and Hermes enablement.
2. Build the production and Caddy images, and publish the signed update mirror
   ([docs/updates.md](docs/updates.md)).
3. `./bin/mise run dist:site -- <ver>` creates the public base image plus a
   separate `SEED_DATA` USB image (default; pass `--single-usb` for the
   embedded-seed flow).
4. Write the image(s) to USB, enable UEFI boot (and Secure Boot Setup Mode /
   key enrollment where supported), boot the N100 and wait for install.
5. From a tailnet machine run `./bin/mise run bootstrap -- --host <tailnet-ip>`,
   then retrieve the LUKS recovery key from the console, approve the Tailscale
   subnet route, and verify the N100 checklist in
   [docs/hardware.md](docs/hardware.md).

Day-2 operation, monitoring and rollback are covered by
[docs/operations.md](docs/operations.md) and [docs/updates.md](docs/updates.md).

## Current verification status

Authoritative test methodology is in [docs/testing.md](docs/testing.md); dated
historical evidence is in [docs/history.md](docs/history.md). Live operational
status is not tracked in this repository — query `homelab-status` /
`/var/lib/homelab/reconcile-status.json` and `health_checks.py` on `mgmt`.

- **Host-side validation (`./bin/mise run test`, 2026-12-24):** 28 passed,
  0 failed on this checkout; 110 Python unit tests. The four patches apply and
  the Go build/tests, gofmt, patch assertions, GPT raw/ISO checks, baked-app
  header checks, production manifest checks and UKI signature verification
  pass. Seed hygiene was skipped because this checkout has no `secrets/`.
- **QEMU E2E (last recorded 2026-12-22, not re-run during the docs cleanup):**
  wired **19/19**, Wi-Fi **43/43**; bootstrap + A/B update + gpu-support +
  rollback **97 RESULT lines, 0 failures**; full operator bootstrap (six guests
  at the time, predating the `monitoring` guest) **39 checks green**;
  real-tailnet **23 probe results / 29 client checks** with 0 failures.
- **Physical N100 (2026-12-22):** validated boot, custom Secure Boot keys,
  TPM unlock, WPA2-class Wi-Fi/Tailscale, production ACME via deSEC, operator
  bootstrap (six guests at the time, predating the `monitoring` guest), Hermes
  SSH/VNC/webapp and live OS upgrades. See `docs/hardware.md` for remaining
  hardware checks.
- **Monitoring:** the `monitoring` guest (Prometheus/Grafana/Loki), its
  metrics/logging host settings, Caddy Grafana route and health checks are in
  the catalog and implementation; unit tests cover the wiring, but no recorded
  QEMU or N100 run verifies the current seven-guest catalog end-to-end. Live
  status is reported by the management health checks (not recorded here).

Still unverified or unautomated: WPA3-SAE on the physical AP, exact chipset/
firmware log capture, LAN-side `:8443` isolation from a separate host,
recovery-key restore, scheduled maintenance-window update checks, firmware-
dropped Secure Boot manual enrollment, physical `next_boot_version: oldest`
rollback, guest backups, visual TUI footer confirmation, Quick Sync/i915
transcode, a recorded seven-guest integration test (including `monitoring`),
and E2E runs against the latest built images. See `docs/hardware.md` and
`docs/testing.md`.

## Known limitations and security notes

- A single-USB site image contains the Wi-Fi PSK and Tailscale auth key in
  plaintext on the seed partition until first-boot scrub. Use the default
  separate `SEED_DATA` USB flow for better hygiene; treat single-USB images and
  `.seed.tar` copies as secrets (`docs/security.md`, `docs/provisioning.md`).
- If N100 firmware cannot enroll custom Secure Boot keys, installation
  requires upstream's degraded mode (`security.missing_secure_boot: true`,
  Secure Boot disabled, physical TPM still required):
  `seed/templates/install-degraded.yaml`.
- OS rollback is manual (boot menu, or `next_boot_version: oldest` if firmware
  honours it); there is no automatic boot-count rollback with UKI profiles.
  Host A/B rollback does not cover guest disks or application data; plan
  independent guest backups (`docs/updates.md`).
- Custom updates require the custom signed update channel; upstream update
  servers cannot verify against our image (`docs/updates.md`).
- `gpu-support` ships the open GPU stack and firmware plus base kernel modules
  (i915/xe/amdgpu/nouveau/ivpu); proprietary NVIDIA userland and NVIDIA kernel
  modules are not built.
- IPv6 on the wireless uplink is not configured and `homelab0` is IPv4-only.
- Existing implementation note: patches `0001` and `0003` both add the same
  management-guest `:8443` firewall rule (duplicate/harmless; see
  `docs/history.md`).

## Documentation map

- [docs/architecture.md](docs/architecture.md) — authority model, upstream analysis, patch set, guest catalog, networking and firewall.
- [docs/build.md](docs/build.md) — rootless image build, patch regeneration, signing keys.
- [docs/development.md](docs/development.md) — client/builder environments, host setup, secrets, command reference.
- [docs/provisioning.md](docs/provisioning.md) — seed modes, USB flows, install and operator bootstrap.
- [docs/operations.md](docs/operations.md) — reconciliation loop, approvals, monitoring, least privilege.
- [docs/updates.md](docs/updates.md) — custom update channel, A/B staging, rollback and recovery.
- [docs/security.md](docs/security.md) — security model, credential exposure, signing and recovery-key handling.
- [docs/testing.md](docs/testing.md) — test suite and latest recorded verification results.
- [docs/hardware.md](docs/hardware.md) — N100 Wi-Fi/firmware/TPM/GPU notes and remaining checks.
- [docs/troubleshooting.md](docs/troubleshooting.md) — Wi-Fi, firewall, monitoring, install and build diagnostics.
- [docs/history.md](docs/history.md) — dated development and verification record.
- [docs/tasks.md](docs/tasks.md) — generated mise task index (`./bin/mise run docs:tasks`).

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
the code to avoid per-file license bookkeeping; see `docs/` for design and
build details.
