# Network architecture

## Topology

```text
                 Wi-Fi access point (WPA2/WPA3-Personal)
                          │  802.11 association only
                          ▼
   ┌────────────────────────── IncusOS host ──────────────────────────┐
   │  wlan0 (kernel wireless device, e.g. iwlwifi/AX101 on S12 Pro)   │
   │     • iwd        : L2 association, roaming/reconnect, profiles    │
   │     • networkd   : DHCPv4/static IPv4, routes, DNS, MTU           │
   │     • nftables   : input policy, API restriction, host firewall   │
   │                                                                   │
   │   IPv4 forwarding + homelab0 NAT bridge (10.10.0.0/24)            │
   │        │                                                          │
   │        ├── LXC containers: mgmt/update-server/caddy/test-app      │
   │        └── Hermes VM: SSH/VNC + persistent disk                   │
   │                                                                   │
   │  Tailscale (host)  ── advertised 10.10.0.0/24 subnet route        │
   └───────────────────────────────────────────────────────────────────┘
```

### Why not bridge guests onto Wi-Fi?

Standard 802.11 client (infrastructure) mode does not provide a transparent
Ethernet bridge: the AP enforces the 3-address frame format and MAC addresses
of arbitrary guest frames cannot be sent over the air without WDS/4-address
support. IncusOS's default `incusbr0` remains available for Incus defaults, but
the service layer creates a dedicated NAT bridge through OpenTofu:

* `homelab0`: `10.10.0.1/24`, `ipv4.nat=true`, `ipv6.address=none`, created
  during operator bootstrap.
* Service guests have static addresses on `homelab0`; outbound traffic is
  routed and source-NATed by the host through `wlan0` and survives Wi-Fi
  reconnects and host reboots.
* Each guest receives an nftables input policy rendered by
  `scripts/render_config.py` and installed by the `base` Ansible role: Caddy
  accepts 80/443 from the tailnet (80 redirects to HTTPS), backends accept their port from Caddy, Hermes
  accepts SSH/VNC from the tailnet and management, and all other guest ingress
  is dropped.
* Guest-to-guest traffic uses the `homelab0` bridge; backend services rely on
  their guest firewalls to restrict sources to Caddy or management.

## Interface ownership (one manager per layer)

| Layer | Owner | Configuration |
|---|---|---|
| 802.11 association, WPA2-PSK / WPA3-SAE, reconnect | **iwd** | profiles in `/var/lib/iwd` (0600); `/etc/iwd/main.conf` sets `EnableNetworkConfiguration=false` |
| IPv4 addressing (DHCP/static), default route, DNS, NTP servers, MTU | **systemd-networkd** + resolved | generated `20-wireless-<name>.network` matched by `MACAddress`, same template logic as wired |
| Firewall / NAT | **nftables** (IncusOS `inet incus-osd` chains + Incus NAT rules for `homelab0`) | `ApplyInputFilters`, `ApplyForwardFilters`, `ApplyNotrackFilters` |
| Guest bridge DHCP/DNS/NAT | **Incus / OpenTofu** | `homelab0` created in `tofu/` (10.10.0.1/24, NAT) |

`iwd` is explicitly told not to configure addresses, so there is no
competition with `systemd-networkd`; `iwd` profiles are rewritten from the
IncusOS network config on every `ApplyNetworkConfiguration` call, so the
IncusOS encrypted state is the source of truth.

## Configuration model

`network.yaml` (seed) / API `PUT /1.0/system/network` gains optional
`interfaces[].wireless`:

```yaml
interfaces:
  - name: wifi                 # logical IncusOS interface name
    hwaddr: auto               # or explicit MAC; "auto" = the single wireless device
    addresses: [dhcp4]         # also static CIDR, dhcp6, slaac supported by upstream
    required_for_online: ipv4
    firewall_rules:
      - action: accept
        protocol: udp
        port: 41641            # Tailscale WireGuard (fixed port in services.yaml)
      - action: drop           # drop everything else from the LAN on wlan0
    wireless:
      ssid: "MyNetwork"
      passphrase: "…"          # 8–63 chars; hidden: true optional
```

An external `wifi.yaml` seed can supply `ssid`/`passphrase` separately:

```yaml
version: "1"
interfaces:
  - name: wifi
    ssid: "MyNetwork"
    passphrase: "…"
```

`ApplyWifiSeed` merges it into the existing network interface of that name
(creating one with DHCPv4 and `hwaddr: auto` if the network seed did not
declare it) and rejects an SSID conflict. Validation enforces SSID ≤ 32 bytes,
WPA passphrase 8–63 printable characters, rejects `bridge`/`ethernet` options
on wireless interfaces, and rejects using a wireless interface as a bond
member or VLAN parent. Wireless interfaces do not get `_p…` udev renames,
bridge/veth devices or link files.

### Persistence across boots and updates

* After first boot the merged network config (including the SSID/passphrase)
  is stored in IncusOS's encrypted state file
  (`/var/lib/incus-os/state.txt`, TPM-sealed LUKS partition).
* The iwd profile (`=<hex-ssid>.psk` or `<ssid>.psk`, 0600) lives in
  `/var/lib/iwd`, which is in the initrd cleanup allowlist so it survives root
  partition cleanup and A/B updates.
* The plaintext credentials are scrubbed from the unencrypted seed partition
  after a successful apply (see `docs/security.md`).
* Default route metric etc. follow upstream networkd defaults (DHCP route
  metric 100); no custom routing is required for a single uplink.

## Startup and failure behaviour

* On boot with wireless configured, `ApplyNetworkConfiguration` writes the iwd
  profile, starts/restarts `iwd`, restarts `systemd-networkd`, waits up to
  **90 s** for iwd association (`waitForWireless`) and up to the remaining
  network deadline for networkd online state + IP (`waitForNetworkOnline`).
* If the AP is down or DHCP fails **at daemon startup**, IncusOS logs warnings
  and continues booting so the local API/console and Incus are available;
  iwd and networkd keep retrying in the background. DNS/NTP checks are skipped
  with a warning until connectivity returns. When association comes back,
  DHCP/route/DNS recover automatically without a reboot (tested via AP outage
  simulation in the QEMU E2E suite).
* For API-initiated config changes (`isDaemonStartup=false`), timeouts are
  hard errors and the existing API confirmation/rollback flow applies.
* When online, `RequiredForOnline` behaves as upstream.

## nftables rules added

Table `inet incus-osd`, chain `input` (rebuilt on every apply):

1. **Management access and restriction:**
   `iifname homelab0 ip saddr 10.10.0.2 tcp dport 8443 accept` followed by
   `iifname != lo iifname != _tailscale0 tcp dport 8443 drop` — Incus API,
   IncusOS API (`/os` proxy) and UI port 8443 are reachable from loopback, the
   Tailscale interface and the management guest only; the LAN and all other
   guests stay dropped.
2. **Per-interface chain** (only for interfaces with `firewall_rules`, matched
   on the real kernel device `wlan0` for wireless):
   * baseline accept/drop rules: established/related, invalid drop, ICMP
     echo/unreachable/time-exceeded, IPv6 NDP, **DHCPv4 client replies
     (udp 67→68) and DHCPv6 replies (udp 547→546)**, then
   * user rules in order: our Wi-Fi interface accepts UDP 41641 (Tailscale
     WireGuard direct connections, authenticated/encrypted) and then drops all
     remaining inbound traffic to the host on `wlan0`.

Forward filtering (`ApplyForwardFilters`) treats the wireless device like a
wired physical interface (skips renaming/MAC tables, includes it in the
managed-interface set). Incus's NAT rules for `homelab0` are created with the
network; outbound guest traffic is masqueraded out `wlan0`.

## Service ingress and tailnet access

The host is the only Tailscale node and advertises `10.10.0.0/24` (approve the
subnet route in the tailnet admin console). Tailscale's subnet-router SNAT is
enabled by default, so tailnet clients appear to guests with the host's
`homelab0` address (`10.10.0.1`); guest firewalls allow both `10.10.0.1` and
the original tailnet range (`100.64.0.0/10`). Tailnet clients reach Caddy at
`10.10.0.10:443` (plain HTTP on `:80` returns a permanent redirect to HTTPS);
Caddy proxies to backend guests on `homelab0`. Backend guest
firewalls accept only Caddy (`10.10.0.10`) for HTTP ports and management
(`10.10.0.2`) or the tailnet (`100.64.0.0/10`, `10.10.0.1`) for Hermes
SSH/VNC. The host API on 8443 is never exposed to the LAN.

Private-zone names map the modalities as follows: `caddy`, `test`, `hermes`
(and unknown names) resolve to Caddy `10.10.0.10`; `hermes-ssh` and
`hermes-vnc` (from `dns_records` in `config/homelab.yaml`) resolve to the
Hermes VM `10.10.0.40`, so `ssh …@hermes-ssh.<lab_domain>` and
`vncviewer hermes-vnc.<lab_domain>:5900` work over the tailnet alongside
`https://hermes.<lab_domain>` through Caddy.

## IPv6

IPv4 is the reliability target. `addresses: [dhcp4]` is what the appliance
seed configures; networkd's IPv6 support is inherited from upstream and link-
local addresses may exist, but no SLAAC/DHCPv6 is configured by default.
`homelab0` is IPv4-only (`ipv6.address=none`); this is independent of Wi-Fi
IPv6. This is documented as a deliberate scope decision, not a regression:
enabling `dhcp6`/`slaac` on the wireless interface is a config change, not a
code change, and was not tested.
