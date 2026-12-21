# Network architecture

## Topology

```
                 Wi-Fi access point (WPA2/WPA3-Personal)
                          │  802.11 association only
                          ▼
   ┌────────────────────────── IncusOS host ──────────────────────────┐
   │  wlan0 (kernel wireless device, e.g. iwlwifi/AX101 on S12 Pro)   │
   │     • iwd        : L2 association, roaming/reconnect, profiles    │
   │     • networkd   : DHCPv4/static IPv4, routes, DNS, MTU           │
   │     • nftables   : input policy, API restriction, host firewall   │
   │                                                                   │
   │   IPv4 forwarding + Incus bridge NAT (incusbr0, 10.x.x.0/24)      │
   │        │                                                          │
   │        ├── system containers / VMs  (DHCP + DNS from Incus)       │
   │        └── Hermes VM                (SSH/VNC, persistent volume)  │
   │                                                                   │
   │  Tailscale (host)  ── management access only (API 8443 via        │
   │                       tailscale0 or loopback; advertised 10.x/24) │
   └───────────────────────────────────────────────────────────────────┘
```

### Why not bridge guests onto Wi-Fi?

Standard 802.11 client (infrastructure) mode does not provide a transparent
Ethernet bridge: the AP enforces the 3-address frame format and MAC addresses
of arbitrary guest frames cannot be sent over the air without WDS/4-address
support. IncusOS's default **Incus-managed NAT bridge** is retained unchanged:
`apply_defaults: true` in `incus.yaml` creates storage pool `local`, network
`incusbr0` (IPv4 + IPv6 ULA, DHCP, DNS via Incus's dnsmasq) and puts `eth0` on
the default profile. Guest traffic is routed and source-NATed by the host
through `wlan0`, so it survives Wi-Fi reconnects and host reboots exactly as
wired Internet sharing does.

Guest-side controls available without changing Incus:
* static DHCP leases / IP reservations via Incus `network` config
  (`ipv4.dhcp.ranges`, `bridge.hwaddr`, per-instance `ipv4.address`),
* guest-to-guest connectivity on `incusbr0` (Incus default),
* ACLs/firewall on `incusbr0` via Incus network ACLs (`incus network acl`) if
  guest isolation is desired later.

## Interface ownership (one manager per layer)

| Layer | Owner | Configuration |
|---|---|---|
| 802.11 association, WPA2-PSK / WPA3-SAE, reconnect | **iwd** | profiles in `/var/lib/iwd` (0600); `/etc/iwd/main.conf` sets `EnableNetworkConfiguration=false` |
| IPv4 addressing (DHCP/static), default route, DNS, NTP servers, MTU | **systemd-networkd** + resolved | generated `20-wireless-<name>.network` matched by `PermanentMACAddress`, same template logic as wired |
| Firewall / NAT | **nftables** (IncusOS `inet incus-osd` chains + Incus's own NAT rules for `incusbr0`) | `ApplyInputFilters`, `ApplyForwardFilters`, `ApplyNotrackFilters` |
| Guest bridge DHCP/DNS/NAT | **Incus** | default `incusbr0` from `apply_defaults` |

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
  is stored in IncusOS's encrypted state file (`/var/lib/incus-os/state.txt`,
  TPM-sealed LUKS partition).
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

1. **Management restriction (always first):**
   `iifname != lo iifname != tailscale0 tcp dport 8443 drop`
   — Incus API, IncusOS API (`/os` proxy) and UI port 8443 are unreachable
   from the LAN or guests; only loopback or the Tailscale interface can reach
   it. Tailscale itself dials `https+insecure://localhost:8443` (upstream
   behaviour).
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
managed-interface set). Incus's own NAT rules for `incusbr0` are unchanged;
outbound guest traffic is masqueraded out `wlan0`.

## Tailscale and remote management

`services.yaml` (real seed) enables Tailscale with `port: 41641` (matching the
firewall acceptance), `advertised_routes: [10.10.0.0/24]` (so the tailnet can
reach guests behind IncusOS when subnet routes are approved), and
`accept_routes: false`, `accept_dns: false` (the host uses DNS from DHCP unless
configured otherwise; split DNS for `*.lab.<domain>` is handled on the tailnet
side). Host SSH is not enabled; management uses the Incus/IncusOS API over the
tailnet and the Tailscale SSH/ Incus console as configured later.

## IPv6

IPv4 is the reliability target. `addresses: [dhcp4]` is what the appliance
seed configures; networkd's IPv6 support is inherited from upstream and link-
local addresses may exist, but no SLAAC/DHCPv6 is configured by default. Guest
IPv6 on `incusbr0` is Incus's default ULA; it is independent of Wi-Fi IPv6.
This is documented as a deliberate scope decision, not a regression: enabling
`dhcp6`/`slaac` on the wireless interface is a config change, not a code
change, and was not tested.
