# Troubleshooting

## Console, logs and where things live

There is no host SSH: use the local console TUI (`tty0`; serial console if
`kernel.yaml` sets `/dev/ttyS0`) and the API through Incus/Tailscale. QEMU
serial output is in `out/test-e2e/<mode>-<stamp>/serial.log` (ANSI output; use
`strings` or an ANSI viewer); probe results and diagnostics are on the ESP in
`incusos-test-results.txt`. Live status: `homelab-status`,
`/var/lib/homelab/reconcile-status.json` and `scripts/health_checks.py` on
`mgmt`; logs are under `/var/log/homelab/`.

Key paths: encrypted state `/var/lib/incus-os/state.txt`; iwd profiles
`/var/lib/iwd/*.psk` (0600); seed partition
`/dev/disk/by-partlabel/seed-data` (raw tar, unencrypted, scrubbed after first
boot); generated network `/run/systemd/network/20-wireless-wifi.network`;
nftables table `inet incus-osd`.

## Wi-Fi

1. Interface missing or `unavailable`: suspect missing driver/firmware
   (`lspci -nnk`, `dmesg`) or iwd not running.
2. Check `iwctl station wlan0 show` (`State: connected`). If not: check
   `/var/lib/iwd/<ssid>.psk` or `=<hex-ssid>.psk` mode 0600; seed merge
   (`wifi.yaml` syntax, SSID ≤32 bytes, passphrase 8–63 chars); and
   `journalctl -u iwd -b` for authentication, SSID, regulatory or WPA3 errors.
3. Associated but no IP: run `networkctl status wlan0` and
   `journalctl -u systemd-networkd`; `/etc/iwd/main.conf` must keep
   `EnableNetworkConfiguration=false` (iwd is L2-only); confirm the generated
   `.network` matches the device's `MACAddress=`.
4. DNS/NTP warnings at boot are non-fatal; check `resolvectl status wlan0` and
   AP DHCP options.
5. Boot waits 90 s for association then continues with a warning; iwd/networkd
   retry and recover when the AP returns. Trigger a missed update check later
   with `POST /os/1.0/system/update/:check`.
6. Handshake failures: verify WPA2/WPA3 mode and passphrase; try WPA2-only.
   The generated configuration does not randomize MAC; if a custom configuration
   does, set `AddressRandomization=no`.

## Networking, firewall and monitoring

- Port 8443 unreachable from the LAN is intentional on Wi-Fi (see
  `docs/architecture.md`); check `nft list chain inet incus-osd input`. The
  wired `ethernet` interface accepts 8443 from RFC1918 sources as the recovery
  path; if it is unreachable there, confirm the cable/DHCP lease, that the
  interface has its `accept ... port: 8443` rules, and that the client presents
  a trusted certificate.
- Tailscale not connecting: `services.yaml` applies only on the first installed
  boot; verify auth key, outbound UDP 41641, NTP/time, and `tailscale status` /
  `tailscale netcheck`. Update a live key via `PUT /os/1.0/services/tailscale`.
- Guests lack internet: check `incus network show homelab0` (`ipv4.nat=true`),
  IPv4 forwarding (`ip_forward=1`), Incus NAT rules and the host route via
  `wlan0`.
- Guest IPv6 is not configured; do not rely on it.
- Guest service unreachable: inspect `/etc/nftables.conf` rendered from the
  catalog; Caddy is the only HTTP ingress, `mgmt` SSH allows only Hermes, and
  monitoring admits Grafana only from Caddy and Loki only from the host.
- Stale `_acme-challenge` TXT records: deSEC's authoritative servers can lag
  behind API writes by a couple of minutes, so the Caddy TLS blocks wait 5m
  (`propagation_delay 5m`) before asking Let's Encrypt to validate. Failed
  issuance attempts can leave old TXT values behind; delete the entire
  `_acme-challenge.<lab_domain>` TXT RRset in the deSEC zone. Issued
  certificates are cached in the `caddy` guest (`/var/lib/caddy`) and are
  unaffected; renewal creates a fresh record. Cleanup errors appear as
  `cleaning up solver` in `journalctl -u caddy`.
- Monitoring target down: check the host settings, trusted `metrics`-type
  certificate (`incus config trust list`) and host certificate SAN described in
  `docs/operations.md`; Grafana's password is `/etc/grafana/admin-password`
  (0600 root). Host-only settings must be applied and undone manually.
- Jellyfin: `incus exec -T jellyfin -- systemctl status jellyfin` (or
  `journalctl -u jellyfin`), check `/dev/dri/renderD128` is readable by the
  `jellyfin` user and the ffmpeg QSV test in the role; if the Roku cannot
  connect, confirm the host network config has the LAN TCP 443 accept rule
  (`./bin/mise run network:apply`), the router resolves
  `jellyfin.<lab_domain>` to Atlas's LAN IP, and the `lan-jellyfin-tls` proxy
  device on `caddy` listens on host 443 (`incus config device show caddy`).
  Plain HTTP 8096 is intentionally confined to `homelab0`; do not expose it on
  the LAN. The generated admin password is in the guest at
  `/etc/jellyfin-admin-password`.

## Install, boot and updates

- Secure Boot errors: firmware must be UEFI (CSM off) with Secure Boot capable;
  in QEMU use `OVMF_CODE_4M.secboot.fd`. A strict seed fails when firmware has
  Secure Boot disabled; a degraded seed (`missing_secure_boot: true`) fails when
  Secure Boot is on — use the matching seed.
- No target or wrong disk: the real seed selects `bus: nvme`, `min_size: 50GiB`;
  ensure only the NVMe matches (the install USB is excluded). An existing
  partition table is refused by design (`ForceInstall` false); wipe the disk or
  configure force-install.
- USB left attached: the installer detects the install-complete EFI variable
  and waits for media removal instead of reinstalling.
- `Certificate already in trust store` or fallback HTTPS listener after an
  app/OS version change: patch 0004 should skip trusted preseed certificates;
  verify `/os/1.0/applications/incus` reports `initialized: true`.
- Update S/MIME error: the provider index is not signed by our update CA or the
  mirror server is unavailable; check `provider.yaml`, `publish:update` and
  `update-server`. Baked apps still start.
- Recovery key not retrieved: retrieve it from the console/security API and
  store it offline before firmware changes; a lost key after a PCR change is
  unrecoverable.
- Update mirror: reconciliation does not restage `/srv/update-mirror/os`; re-run
  bootstrap or use
  `incus file push -p <file> atlas:update-server/srv/update-mirror/os/<path>`.

## Build and test

- `mkosi` missing or wrong version: use the pinned builder toolchain (upstream
  expects 27.x).
- `mkdir upload: no such file` from `generate-manifests`: `publish_update.py`
  creates `<src>/upload/`.
- QEMU Secure Boot/TPM errors: use OVMF secboot firmware and ensure `swtpm` is
  available.
- Test AP not starting: inspect `APLOG`/`APSTATE` in results or
  `/run/incusos-test/ap.log`; confirm `probe.yaml` has `wifi_test: true`.
- Full QEMU killed near 4 GiB: launch with
  `systemd-run --user --property=MemoryMax=16G` (see `docs/testing.md`).
