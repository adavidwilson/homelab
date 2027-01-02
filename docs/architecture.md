# Architecture

`config/homelab.yaml` is the authoritative service catalog.
`scripts/render_config.py` derives OpenTofu variables, the Ansible inventory,
per-guest nftables rules, Caddy routes and private DNS records from it. Change
the catalog (or the owning script/role), never generated values.

Authority: upstream changes are only `patches/*.patch`, applied in filename
order by `scripts/build.sh` to the commit in `upstream.lock`; never edit
`out/src/incus-os`. Host network/firewall rules live in `tofu/main.tf`,
`scripts/render_config.py`, `ansible/roles/base/templates/nftables.conf.j2`
and patch `0001`; monitoring host settings live in
`ansible/playbooks/bootstrap-finalize.yml`. Live operational status is not
stored in this repository: query `homelab-status`,
`/var/lib/homelab/reconcile-status.json` and `scripts/health_checks.py` on
`mgmt`.

## Image customization

Upstream IncusOS assumes every physical interface is Ethernet, owns L3 with
systemd-networkd, exposes an mTLS API on 8443, and updates signed A/B slots from
an update provider. This project keeps that model and adds six patches:

- `0001`: Wi-Fi via iwd (association only) plus networkd L3, `wireless`/`wifi.yaml`
  seed support with post-apply scrubbing, API-8443 firewall restriction, and
  `/var/lib/iwd` preserved across root cleanup.
- `0002`: rootless build and app filters (no NVIDIA kernel modules or userland,
  skipped Sphinx docs).
- `0003`: baked signed `incus` and `gpu-support` sysexts in seed-data.
- `0004`: skip already-trusted preseed certificates when a baked-app version
  change re-applies the Incus preseed.
- `0005`: route metrics: `route_metric` on interfaces, bonds and VLANs sets the
  DHCP, DHCPv6 and IPv6 RA route metric (default 100), and a route's `metric`
  emits `Metric=` for explicit routes.
- `0006`: wired LAN fallback: `hwaddr: auto` also selects the single wired
  Ethernet device, and the global 8443 drop runs after the per-interface
  firewall rules so an interface can explicitly accept the API.

`test/overlay/` is copied only into test builds; production images contain no
probe, bootstrap service or secret.

Wi-Fi layer ownership is fixed: iwd handles WPA2/WPA3 association and reconnect
(`EnableNetworkConfiguration=false`), networkd owns addressing/routes/DNS/NTP,
and nftables filters. Wireless interfaces skip bridging/veth/rename;
`hwaddr: auto` selects the only wireless device so seeds are portable.
Credentials live in the encrypted state file and `/var/lib/iwd` (0600) and are
scrubbed from the unencrypted seed partition after a successful apply. Boot
tolerates an unreachable AP: iwd/networkd retry in the background while the
console/API and Incus start; API-initiated changes keep hard timeouts.

## Service platform

`tofu/` creates `homelab0` (`10.10.0.1/24`, IPv4 NAT, no IPv6) and the catalog
guests; the `homelab` profile is unprivileged with no nesting. Hermes is the
only VM; all other guests are unprivileged LXC containers. `ansible/` owns
roles and playbooks; bootstrap and reconciliation use the same OpenTofu root
and playbooks. `mgmt` reaches the host API directly over `homelab0`;
operator/Ansible access otherwise uses the host Incus API.

Caddy runs the pinned native deSEC-enabled binary inside its container (no
nested runtime) and terminates HTTPS for catalog services with a wildcard
certificate; `dns` is authoritative for `*.lab.<domain>` and points names at
Caddy except private `dns_records`. Monitoring runs Prometheus/Grafana/Loki;
Jellyfin runs on `jellyfin` (`10.10.0.30`) with the N100 GPU passed through
for Quick Sync transcodes; LAN Rokus use Caddy's Jellyfin-only HTTPS listener
through the `lan-jellyfin-tls` proxy on the `caddy` guest (host TCP 443 to
Caddy TCP 9443, no cleartext LAN listener); torq runs on `torq`
(`10.10.0.31`) as the pinned static binary from its container image, with
SQLite and attachments in `/var/lib/torq`;
Hermes runs SSH/VNC behind private DNS records and webapp on port 9120;
`update-server` serves the signed mirror on 8080; `test-app` verifies proxying
and isolation.

## Network and firewall

Guests cannot bridge onto Wi-Fi (802.11 3-address limit), so guest traffic goes
`guest -> homelab0 NAT -> host -> wlan0 -> AP`. The host is the only Tailscale
node, advertises `10.10.0.0/24` (approve the subnet route), and its
subnet-router SNAT rewrites tailnet sources to `10.10.0.1`, so guest firewalls
allow both `10.10.0.1/32` and `100.64.0.0/10`.

The host API/UI port 8443 is dropped on every interface except `lo`,
`_tailscale0`, `mgmt` (`10.10.0.2` on `homelab0`) and interfaces whose own
firewall rules explicitly accept 8443 (the real seed's wired `ethernet`
interface accepts it from RFC1918 sources as the Wi-Fi recovery path). Baseline
input accepts DHCP replies; `wlan0` accepts Tailscale WireGuard UDP 41641 and
Caddy TCP 443 from `192.168.1.0/24` (the Roku/JellyRock HTTPS ingress), then
drops. Each guest gets a default-deny nftables input policy from the
catalog.

Adding a service: add a guest entry to `config/homelab.yaml`, any
`http_services`/`dns_records`, a role under `ansible/roles/`, and
least-privilege rules in `firewall_rules_for()` in `scripts/render_config.py`;
use a VM only when a container cannot work.
