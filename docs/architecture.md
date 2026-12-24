# Architecture and authoritative sources

This document describes how the Wi-Fi-enabled IncusOS appliance is built and
how its service platform is organized. It also names the authoritative source
for each class of information so documentation never becomes a competing
configuration database.

## Documentation authority model

When documentation and implementation disagree, the implementation below is
authoritative — fix the documentation. Values that appear in tables in this
document are derived from these sources and checked by `tests/test_documentation.py`.

| Information | Authoritative source |
|---|---|
| Service inventory, addresses, resource allocations, guest configuration | `config/homelab.yaml` → rendered by `scripts/render_config.py` |
| HTTP routes and private DNS records | `config/homelab.yaml` (`http_services`, `dns_records`) → rendered Caddyfile/dnsmasq config |
| Network topology and firewall policy | `tofu/main.tf` (`homelab0`), `scripts/render_config.py`, `ansible/roles/base/templates/nftables.conf.j2`, host rules in `patches/0001-wireless-iwd-network-and-seed-support.patch`, host metrics/logging in `ansible/playbooks/bootstrap-finalize.yml` |
| IncusOS customization and upstream patches | `patches/*.patch` applied to the commit in `upstream.lock` |
| Build prerequisites and procedures | `scripts/build.sh`, `env/toolchain/`, `versions.lock`, `env/toolchain/versions.env`, `docs/build.md` |
| Installation and operator bootstrap | `scripts/make_seed.py`, `seed/templates/`, `site.env.example`, `scripts/bootstrap.sh`, `docs/provisioning.md` |
| Provisioning and configuration management | `tofu/`, `ansible/`, `scripts/render_config.py`, `scripts/reconcile.py`, `mgmt/`, `docs/operations.md` |
| Security architecture and credential lifecycle | seed/scrub code in `patches/0001`, `scripts/make_seed.py`, `scripts/bootstrap.sh`, `docs/security.md` |
| Update and rollback procedures | `scripts/publish_update.py`, `update.yaml`/`provider.yaml` rendered by `scripts/make_seed.py`, `mgmt/files/homelab_rollback.py`, `docs/updates.md` |
| Testing methodology and verification status | `scripts/validate_project.sh`, `tests/`, `scripts/test_*.py`, `docs/testing.md`; dated historical evidence in `docs/history.md` |
| Software versions and upstream dependencies | `versions.lock`, `upstream.lock`, `ansible/requirements.yml`, `env/toolchain/versions.env`, `env/toolchain/requirements.lock` |
| Current operational status | Live deployment state: `homelab-status`, `/var/lib/homelab/reconcile-status.json`, and `scripts/health_checks.py` on `mgmt` (not duplicated in docs) |

`config/homelab.yaml` is the single service catalog. `scripts/render_config.py`
renders OpenTofu variables, the Ansible inventory, per-guest nftables rules,
Caddy routes and private DNS records from it. Do not edit generated values in
isolation; change the catalog or the implementation that owns the value.

## Upstream IncusOS baseline

Pinned upstream: [`lxc/incus-os`](https://github.com/lxc/incus-os) commit
`464517a425e5e06992f4aa8e7ba1a450e34d06ef` (`upstream.lock`). Relevant upstream
behavior:

1. **Physical interface discovery.** `incus-osd` enumerates physical
   interfaces, renames them with udev `.link` files and wraps Ethernet-like
   devices in per-interface bridges plus veth pairs. Every physical interface
   is assumed to support transparent L2 bridging and MAC renaming.
2. **systemd-networkd owns L3.** IncusOS generates `.network`/`.netdev`/`.link`
   files under `/run/systemd/network`, then drives IPv4/IPv6 addressing, DNS
   (`systemd-resolved`), NTP and firewall rules from `SystemNetworkConfig` in
   its encrypted state file.
3. **No wireless support upstream.** There is no iwd, wpa_supplicant,
   wireless firmware package or wireless configuration type; a Wi-Fi-only host
   fails the network-online checks.
4. **Install seed and first boot.** Install media carries a `seed-data`
   partition with a tar archive of YAML seed files (`install`, `network`,
   `applications`, `incus`, `services`, `update`, `provider`, …). An external
   disk labelled `SEED_DATA` takes precedence; `install.yaml` drives the
   unattended install and the seed is merged/cleaned after install.
5. **Networking lifecycle.** Install runs from the live image. Installed boots
   validate the stored network config, generate networkd files, apply
   nftables, restart networkd/resolved, wait for network-online, check DNS/NTP
   and update API state. API network changes use the same path with a
   confirmation/rollback timeout.
6. **Management API.** `incus-osd` exposes an HTTPS API on port 8443, proxied
   by the Incus application under `/os` and using client certificates (mTLS).
   On first boot it can extract trusted certificates from the primary Incus
   preseed (`incus.yaml`).
7. **Updates.** Signed A/B images (ESP, two usr slots with dm-verity and
   signatures, root slots, scratch partitions). The provider (`provider.yaml`)
   points at an update server; the S/MIME-signed `index.sjson` lists versions,
   channels and artifacts; downloads are hash-verified, staged into the
   inactive slot and activated on reboot. Upstream update servers sign with
   upstream keys, so this build uses a custom signed channel.
8. **Build and signing.** Upstream builds with mkosi + Go; UKIs are signed via
   `mkosi.crt/key` and update/verity certs are generated from the test-script
   layout. This project keeps the upstream architecture, builds rootlessly and
   replaces the signing/update chain with a personal key set in `keys/incusos/`.

## Local modifications

All upstream changes are in `patches/`, applied in filename order by
`scripts/build.sh` to a clean checkout of the pinned commit. Never edit files
inside `out/src/incus-os`; regenerate patches instead (see `docs/build.md`).

### `0001-wireless-iwd-network-and-seed-support.patch`

| Area | Change |
|---|---|
| API (`api/system_network.go`, new `api/seed/wifi.go`) | Optional `wireless` object (`ssid`, `passphrase`, `hidden`) on `SystemNetworkInterface`; wireless state reporting (kernel device, iwd state, SSID, connected); `Wifi`/`WifiInterface` seed schema. |
| Network (`internal/network/wireless.go`, `networkd.go`, `networkd_validate.go`, `network_templates.go`, tests) | iwd profile management in `/var/lib/iwd` (0600), `hwaddr: auto`, MAC↔kernel-device resolution, `InterfaceDeviceName` for TUI/status callers; wireless interfaces skip bridge/veth/rename/link files and match `MACAddress=` in `.network`; startup tolerates missing association/DHCP with warnings; validation rejects SSID > 32 bytes, passphrase outside 8–63 chars, bridge/Ethernet options, bond/VLAN membership. |
| Seed (`internal/seed/wifi.go`, `network.go`, tests, `state/struct.go`) | Merge `wifi.yaml` into the network config; `ScrubWifiSeed` deletes `wifi.yaml` and strips passphrases from `network.*` after a successful apply; `ScrubServicesSeed` strips the Tailscale `auth_key` only after the services seed has been applied and persisted. |
| Firewall (`internal/nftables/nft.go`) | Global API restriction (`tcp dport 8443` allowed only on `lo` and `_tailscale0`, plus the management-guest exception on `homelab0` for `10.10.0.2`); DHCPv4/v6 client reply baseline; per-interface wireless input rules; forward filtering for wireless devices. |
| Cleanup (`cmd/initrd-utils/cleanup.go`) | Preserve `/var/lib/iwd` across root cleanup/A/B updates. |
| Packaging | Install `iwd`, `firmware-iwlwifi`, `wireless-regdb`; enable `iwd.service`; `/etc/iwd/main.conf` sets `EnableNetworkConfiguration=false`; drop-in orders iwd `Before=network-pre.target` to avoid a start-job deadlock with `incus-osd`. |
| TUI (`internal/tui/tui.go`) | Resolve logical wireless names (e.g. `wifi`) to the kernel device (`wlan0`) so Wi-Fi addresses appear in the network footer. |
| Tests | Unit tests for iwd profile encoding/escaping, generated `.network` files, validation/exclusions, `HasWireless`, seed merge and passphrase stripping. |

### `0002-build-adjustments-for-rootless-wifi-appliance.patch`

| Area | Change |
|---|---|
| `app-build/build-applications.py` | `INCUSOS_IMAGES` allowlist restricts which app images/artifacts are built; `INCUSOS_SKIP_APPS` drops individual applications (used to skip `nvidia-driver` and `nvidia-open-gpu-kernel-modules`). |
| Base image NVIDIA kernel build | Deletes `mkosi.images/base/mkosi.conf.d/01-kernel-nvidia.{conf,sh}` so the Intel-only target does not build NVIDIA open kernel modules. The gpu-support image still ships the open GPU stack (`linux-firmware-gpu` plus base GPU modules for i915/xe/amdgpu/nouveau/ivpu). |
| Docs packaging | Skips copying Sphinx output when `doc/html` was not built. |
| Secure Boot injection | `scripts/inject-secure-boot-vars.sh` drops its root requirement and uses mtools (`mcopy`) instead. |

### `0003-baked-incus-app.patch`

| Area | Change |
|---|---|
| `cmd/incus-osd/main.go`, new `internal/applications/baked.go` | `EnsureBakedApplications` runs before extension refresh and the startup update check; installs and verifies baked `incus.raw` and `gpu-support.raw` sysexts from seed-data. |
| New `internal/seed/baked.go` | Reads the length-prefixed JSON header at seed-data offset 16 MiB; artifacts are stored back to back from 64 MiB with per-file offset/size/SHA-256. |
| `mkosi.repart/01-seed-data.conf` | Enlarges `seed-data` from 100 MiB to 2 GiB for the baked applications. |
| `internal/nftables/nft.go` | Adds the same management-guest `10.10.0.2 → 8443` accept rule also added by patch 0001. This duplication is an existing implementation defect, harmless at runtime but redundant; it is recorded here rather than fixed during documentation cleanup. |

### `0004-skip-existing-preseed-certificates.patch`

| Area | Change |
|---|---|
| `internal/applications/app_incus.go` | Before `ApplyServerPreseed`, filters out preseed certificates whose PEM fingerprint is already in the Incus trust store (logs `Skipping already trusted preseed certificate`). Baked-app version changes reset Incus's `Initialized` flag; without this filter the re-applied seed fails with `Certificate already in trust store` and starts the fallback HTTPS listener. |

### Project-side test overlay

Production images contain no bootstrap service, repository snapshot or secret;
the baked artifacts are the public signed `incus` and `gpu-support` sysexts.
`test/overlay/` (probe service plus mac80211_hwsim/hostapd/dnsmasq AP
simulator) is copied only into test builds by `scripts/build.sh --test`.
Production images do not contain it, validated by manifest/probe checks.

## Wi-Fi integration

The wireless design keeps one owner per layer:

| Layer | Owner | Configuration |
|---|---|---|
| 802.11 association, WPA2-PSK/WPA3-SAE, reconnect | **iwd** | profiles in `/var/lib/iwd` (0600); `EnableNetworkConfiguration=false` |
| IPv4 addressing, default route, DNS, NTP, MTU | **systemd-networkd** + resolved | generated `20-wireless-<name>.network` matched by `MACAddress=` |
| Firewall / NAT | **nftables** (IncusOS `inet incus-osd` chains + Incus NAT for `homelab0`) | `ApplyInputFilters`, `ApplyForwardFilters`, `ApplyNotrackFilters` |
| Guest bridge DHCP/DNS/NAT | **Incus / OpenTofu** | `homelab0` (`10.10.0.1/24`, NAT) created in `tofu/` |

`network.yaml` (or API `PUT /1.0/system/network`) accepts an optional
`interfaces[].wireless` object (`ssid`, `passphrase`, optional `hidden`). An
external `wifi.yaml` seed can supply credentials separately; `ApplyWifiSeed`
merges it into the named interface (creating one with DHCPv4 and
`hwaddr: auto` if absent) and rejects an SSID conflict. `hwaddr: auto` selects
the single wireless device so a seed is portable across machines.

After first boot the merged network config (including SSID/passphrase) lives
in the encrypted state file `/var/lib/incus-os/state.txt`; iwd profiles live in
`/var/lib/iwd`, which is in the initrd cleanup allowlist and survives root
cleanup/A/B updates. Plaintext credentials are scrubbed from the unencrypted
seed partition after a successful apply (see `docs/security.md`).

On boot, `ApplyNetworkConfiguration` writes the iwd profile, starts/restarts
iwd, restarts networkd, waits up to 90 s for association and the remaining
network deadline for online state/IP. If the AP or DHCP is unavailable at
daemon startup, IncusOS logs warnings and continues booting so the local
console/API and Incus remain available; iwd/networkd keep retrying and
DNS/routes recover without a reboot. For API-initiated changes
(`isDaemonStartup=false`), timeouts are hard errors and the confirmation/
rollback flow applies. `RequiredForOnline` behaves as upstream once online.

## Service platform and guest catalog

`tofu/` manages the `homelab0` bridge (`ipv4.address=10.10.0.1/24`,
`ipv4.nat=true`, `ipv6.address=none`) and all catalog guests. Containers are
unprivileged; the `homelab` profile sets `security.nesting=false` and no guest
uses `security.privileged` or nesting. `ansible/` owns the roles and playbooks;
`scripts/bootstrap.sh` and `scripts/reconcile.py` drive the same OpenTofu root
and playbooks.

| Guest | Address | Type | Resources | Role |
|---|---|---|---|---|
| `mgmt` | `10.10.0.2` | LXC container | 2 CPU / 2 GiB / 12 GiB | Operator-bootstrapped management guest: OpenTofu, Ansible, Git and reconciliation timer; deploy SSH from Hermes only. |
| `update-server` | `10.10.0.3` | LXC container | 1 CPU / 512 MiB / 8 GiB | Serves the signed IncusOS update mirror over HTTP on port 8080 (full mirror ~2.2 GiB). |
| `caddy` | `10.10.0.10` | LXC container | 1 CPU / 512 MiB / 4 GiB | HTTPS ingress for `*.lab.<domain>` using the pinned native Caddy binary with the deSEC DNS-01 module. |
| `monitoring` | `10.10.0.20` | LXC container | 2 CPU / 2 GiB / 30 GiB | Prometheus, Grafana and Loki for Incus host metrics and native Incus logs. |
| `hermes` | `10.10.0.40` | VM | 4 CPU / 5 GiB / 60 GiB | Hermes Agent with SSH and a graphical VNC session; the only VM. |
| `dns` | `10.10.0.53` | LXC container | 1 CPU / 256 MiB / 2 GiB | Private tailnet split-DNS resolver for `*.lab.<domain>` (no public A records). |
| `test-app` | `10.10.0.60` | LXC container | 1 CPU / 256 MiB / 3 GiB | Example backend used to verify Caddy proxying and firewall isolation. |

`config/homelab.yaml` also declares the HTTP services (`caddy`, `test`,
`hermes`, `grafana`) and the private `hermes-ssh` / `hermes-vnc` records.
The table above is a derived view; the catalog is authoritative.

### Runtime details

* **Caddy** runs as an unprivileged LXC guest with the pinned native binary
  (`/usr/local/bin/caddy`, user `caddy`, `CAP_NET_BIND_SERVICE`) built by
  `scripts/build_caddy.sh` via rootless Podman/`xcaddy`
  (`applications/caddy/Containerfile`) and copied by the bootstrap. There is no
  container runtime inside the guest. The binary is Caddy 2.11.9 with
  `caddy-dns/desec` v1.1.1; the deSEC token is in root-owned mode `0600`
  `/etc/caddy/desec.env`, loaded by systemd.
* **Caddyfile** renders an explicit `http://` site that permanently redirects
  to `https://{host}{uri}`, a wildcard HTTPS route for `LAB_DOMAIN` and
  `*.LAB_DOMAIN`, one route per catalog HTTP service (static response or
  reverse proxy), and a 404 fallback. DNS-01 uses `tls_resolvers 1.1.1.1
  9.9.9.9`, `propagation_delay 90s` and `propagation_timeout 10m`; ACME mode is
  selected by `CADDY_ACME_MODE` (staging by default).
* **DNS** (`dns` guest) runs dnsmasq as an authoritative non-recursive resolver
  (`local=/<domain>/`, no `resolv` upstream) answering every name in the lab
  zone with Caddy's address `10.10.0.10`, overridden by `dns_records`
  (`hermes-ssh`, `hermes-vnc` → `10.10.0.40`). No lab service A/CNAME records
  are published in public DNS; the public deSEC zone only contains delegation
  NS records and `_acme-challenge` TXT records used by Caddy. Tailnet split DNS
  points `lab.<domain>` at `10.10.0.53`.
* **Monitoring** (`monitoring` guest) runs pinned Prometheus 3.17.0, Grafana
  13.4.1 and Loki 3.7.11 archives from `versions.lock`. Prometheus scrapes the
  host at `https://10.10.0.1:8444/1.0/metrics` with a client certificate
  generated inside the guest; Loki receives Incus server logs directly through
  Incus's native `logging.loki01.*` configuration (`http://10.10.0.20:3100`,
  `instance=incus`, types `lifecycle,logging`). Grafana is exposed through
  Caddy at `grafana.<lab_domain>`; Prometheus and Loki are not exposed through
  Caddy. See `docs/operations.md` for retention, credentials and host settings.
* **Hermes** is a VM with a desktop/VNC session and the pinned Hermes Agent
  install (full browser/computer-use feature set), its own disk and a 2 GiB
  swapfile. Its Ansible role configures SSH, VNC on display `:1`/port 5900, a
  per-install webapp password in `/home/hermes/.hermes/webapp-password.txt`,
  and the `hermes-gateway.service` drop-in exporting `DISPLAY=:1`. VNC/SSH are
  restricted by the guest firewall and reached through private DNS
  `hermes-ssh`/`hermes-vnc`; the webapp is reverse-proxied by Caddy on 9120.
* **update-server** serves `/srv/update-mirror` with
  `python3 -m http.server 8080`; the bootstrap's `site.yml` stages
  `out/update-mirror` into `/srv/update-mirror/os` when `update_mirror_dir` is
  provided. Reconciliation does not restage the mirror.
* **test-app** is an example backend; **mgmt** is described in
  `docs/operations.md`.

## Network and firewall model

Guests are never bridged onto Wi-Fi (802.11 infrastructure mode enforces the
3-address frame format; arbitrary guest MACs cannot traverse the AP without
WDS). Instead:

```text
guest eth0 -> homelab0 (10.10.0.1/24, NAT) -> host routing -> wlan0 -> Wi-Fi AP
```

The host is the only Tailscale node and advertises `10.10.0.0/24` (approve the
subnet route in the tailnet console). Tailscale subnet-router SNAT is on by
default, so guest firewalls allow both the host bridge address `10.10.0.1/32`
and the original tailnet range `100.64.0.0/10`.

Every guest gets an nftables input policy rendered from the catalog
(`flush ruleset`, default-deny input, established/ICMP/DHCP replies baseline,
ordered catalog rules, forwarded traffic dropped). Effective allowed ingress:

| Guest | Allowed ingress |
|---|---|
| `caddy` | TCP 80 and 443 from the tailnet (`100.64.0.0/10`) and host SNAT (`10.10.0.1/32`). Port 80 only redirects to HTTPS and never serves application content. |
| `dns` | UDP/TCP 53 from the tailnet, host SNAT and `mgmt` (`10.10.0.2`). |
| `update-server` | TCP 8080 from the host (`10.10.0.1`) and `mgmt` (`10.10.0.2`). |
| `test-app` | TCP 8080 from Caddy (`10.10.0.10`) only. |
| `monitoring` | TCP 3000 (Grafana) from Caddy; TCP 3100 (Loki) from the host (`10.10.0.1`). |
| `hermes` | TCP 9120 from Caddy; TCP 22 from `mgmt`, tailnet and host SNAT; TCP 5900 from tailnet and host SNAT. |
| `mgmt` | TCP 22 from Hermes (`10.10.0.40`) only for the deploy SSH user; operator/Ansible access otherwise goes through the host Incus API. |

Host firewall rules added by patch 0001 in `inet incus-osd input`:

1. `iifname homelab0 ip saddr 10.10.0.2 tcp dport 8443 accept` — the
   management guest reaches the host Incus API directly.
2. `iifname != lo iifname != _tailscale0 tcp dport 8443 drop` — the Incus
   API, IncusOS `/os` proxy and UI port are otherwise reachable only through
   loopback and the real Tailscale interface (upstream names its tun
   `_tailscale0`). LAN and other guest bridges stay dropped.
3. Baseline accepts include DHCPv4/v6 client replies. The `wlan0` interface's
   user rules accept UDP 41641 (Tailscale WireGuard) then drop all remaining
   inbound LAN traffic.
4. Forward filtering covers wireless devices like wired physical interfaces;
   Incus NAT for `homelab0` masquerades guest traffic out `wlan0`.

`incusbr0` remains available for Incus defaults and tests, but service guests
are intentionally placed on `homelab0`. IPv4 is the supported target: the seed
uses `dhcp4` on `wlan0`, and `homelab0` has `ipv6.address=none`; DHCPv6/SLAAC
are not configured or tested.

## Provisioning, updates and security pointers

* Installation, seed modes and operator bootstrap: `docs/provisioning.md`.
* Reconciliation loop, monitoring operations and troubleshooting:
  `docs/operations.md` and `docs/troubleshooting.md`.
* Custom update channel, publishing, rollback and recovery: `docs/updates.md`.
* Security guarantees, credential exposure and signing keys: `docs/security.md`.
* Build procedure and reproducibility: `docs/build.md`.

## Adding a service

Add an unprivileged LXC container entry (address, image, resources, role) to
`config/homelab.yaml`, add any HTTP route to `http_services` or private record
to `dns_records`, implement the guest role under `ansible/roles/`, and add its
least-privilege firewall rules to `firewall_rules_for()` in
`scripts/render_config.py`. Use a VM only when a service needs its own kernel
or a desktop session that cannot reasonably run in a container. Prefer native
packages inside the container over nested container runtimes unless a custom
image is required (as with Caddy's deSEC module).
