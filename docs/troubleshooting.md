# Troubleshooting

## Console and logs

- IncusOS is managed through its local console TUI (`tty0`, plus serial console
  if `kernel.yaml` configures `/dev/ttyS0` as in test seeds) and its API via
  Incus over Tailscale. There is no host SSH.
- QEMU tests capture the serial console to
  `out/test-e2e/<mode>-<stamp>/serial.log`; the TUI writes ANSI output there
  (`strings serial.log` or an ANSI-aware viewer shows text).
- In-guest test probe diagnostics land on the ESP in
  `incusos-test-results.txt` (read with `mcopy -i target.img@@1048576` or the
  harness), including `APLOG`/`APSTATE`/`IWCTL_DEVICES` lines.
- Live deployment status: `homelab-status`, `/var/lib/homelab/reconcile-status.json`
  and `scripts/health_checks.py` on `mgmt`; logs in `/var/log/homelab/`.

## Wi-Fi not connecting

1. **Interface missing**: the TUI/API network state should list `wifi` with
   `wireless.interface=wlan0` (or the kernel name). If it reports
   `unavailable` / "expected exactly one wireless device, found 0", suspect a
   missing driver/firmware (`docs/hardware.md`) or iwd not starting.
2. **iwd status**: `iwctl station wlan0 show` should return `State: connected`
   and the SSID. If disconnected:
   - `/var/lib/iwd` should contain `<ssid>.psk` or `=<hex-ssid>.psk` mode 0600;
     if absent, the seed did not merge (check `wifi.yaml` syntax, SSID ≤ 32
     bytes, passphrase 8–63 chars) or scrubbing happened before state saved.
   - `journalctl -u iwd -b` shows authentication failures, wrong SSID,
     regulatory rejection (5 GHz channel not allowed — change AP channel/reg
     domain) or WPA3 mismatch (iwd negotiates SAE when AP requires it; hardware
     must support it).
3. **Associated but no IP**: check `networkctl status wlan0` and
   `journalctl -u systemd-networkd`. The design is iwd L2-only + networkd L3;
   `/etc/iwd/main.conf` must keep `EnableNetworkConfiguration=false`. Confirm
   `20-wireless-wifi.network` exists in `/run/systemd/network` and matches the
   device's `MACAddress=`. Verify AP DHCP.
4. **DHCP works but DNS/NTP fails**: networkd/resolved learns DNS from DHCP;
   check `resolvectl status wlan0`; adjust AP DHCP options or add `network.yaml`
   `dns` nameservers. Startup DNS/NTP checks only warn and do not fail boot.
5. **Association timeout at boot**: startup waits 90 s for association then
   continues with a warning; iwd/networkd retry in the background and
   connectivity recovers automatically when the AP returns (tested by the
   AP-outage probe). The baked Incus/gpu-support apps and `update.yaml`
   `skip_startup_check: true` do not depend on the network; scheduled/manual
   update checks run later once connectivity and the update-server guest are
   up. If an update check failed while offline, trigger
   `POST /os/1.0/system/update/:check` after connectivity returns.
6. **Authentication failure (4-way handshake)**: verify WPA2/WPA3 mode and
   passphrase; try a WPA2-only AP setting first. The generated iwd profile does
   not enable MAC randomization and networkd matches the device's
   `MACAddress=`; if a custom config randomizes the MAC, set
   `AddressRandomization=no` in the generated network config as a workaround.

## Networking and firewall

- **Management UI/API unreachable from LAN**: expected. Port 8443 is dropped
  on every interface except `lo`, `_tailscale0` and the management guest
  exception on `homelab0` (`10.10.0.2`). Use the Tailscale address/name and
  approve route `10.10.0.0/24` for guests. Verify with
  `nft list chain inet incus-osd input`: the management accept rule is followed
  by the 8443 drop; per-wifi rules follow the baseline DHCP/ICMP accepts.
- **Tailscale not connecting**: ensure `services.yaml` was applied (seed is
  only applied on first boot; persisted state/config is in the encrypted
  state), the auth key is valid (use a fresh key and update via the IncusOS
  API if revoked/expired), outbound UDP 41641 is allowed by the AP/router, and
  NTP/time is correct for TLS. Use `tailscale status`/`tailscale netcheck`
  diagnostics.
- **Guests have no internet**: `homelab0` is created by OpenTofu with
  `ipv4.nat=true`; check `incus network show homelab0`, IPv4 forwarding
  (`ip_forward=1`, set by Incus), Incus NAT rules and the host default route
  via `wlan0`; test `ping 10.10.0.1` and DNS from the guest. The Wi-Fi QEMU
  test exercises guest → `homelab0` NAT → `wlan0` → simulated AP → slirp.
- **Guest IPv6**: not configured on Wi-Fi or `homelab0` by default (IPv4
  primary). Do not rely on guest IPv6 without changing network config and
  testing.
- **Guest service unreachable**: check the catalog-derived nftables rules
  (`/etc/nftables.conf` in the guest). Caddy is the only intended ingress for
  HTTP backends; `mgmt` SSH accepts only the Hermes VM; the monitoring guest
  accepts Grafana only from Caddy and Loki only from the host.

## Monitoring

- `scripts/health_checks.py` on `mgmt` reports Prometheus/Loki/Grafana
  readiness, datasource/dashboard provisioning, retention config, listeners,
  the Prometheus `incus` target, Incus logs in Loki and Grafana through Caddy.
- Prometheus scrapes `https://10.10.0.1:8444/1.0/metrics` using
  `/etc/prometheus/tls/metrics.{crt,key}` and verifies the host with
  `/etc/prometheus/tls/incus-host.crt` (`server_name` = site hostname). If the
  target is down, check the host `core.metrics_address` setting, the trusted
  `metrics`-type certificate in `incus config trust list`, and the host
  certificate SAN.
- Loki receives Incus logs only via the host's `logging.loki01.*` settings
  (`target.address=http://10.10.0.20:3100`, `target.instance=incus`,
  `types=lifecycle,logging`); the guest firewall allows TCP 3100 only from
  `10.10.0.1`. No Alloy/syslog collector is involved.
- Grafana admin password: `/etc/grafana/admin-password` (0600 root) inside the
  monitoring guest; Grafana is exposed at `https://grafana.<lab_domain>` via
  Caddy. Prometheus and Loki are intentionally not exposed through Caddy.
- Host-only monitoring settings are not managed by reconciliation/rollback;
  apply/undo them with the exact commands and read back the values (see
  `docs/operations.md`).

## Install and boot

- **"Unable to determine SecureBoot state. IncusOS will only boot on UEFI
  systems."** — firmware is not UEFI/OVMF Secure Boot-capable or the
  `SecureBoot` EFI variable is absent. Check UEFI boot (CSM off); in QEMU use
  `OVMF_CODE_4M.secboot.fd`.
- **"Secure Boot is enabled, but install seed expects it to be disabled"** —
  the seed contains `security.missing_secure_boot: true` while firmware has
  Secure Boot on. Use the strict seed (no `security` section) with firmware
  that can enroll our keys, or disable Secure Boot when using the degraded
  template. Fresh OVMF vars auto-enroll our keys in test seeds.
- **"no target install seed provided, and didn't find exactly one install
  device"** / target mismatch — the real seed selects `bus: nvme`,
  `min_size: 50GiB`. Ensure only the NVMe disk matches; the install USB is
  excluded as source. Test seeds omit the target to exercise single-disk
  selection.
- **Install refuses because a partition table exists** — by design
  (`ForceInstall` false). Wipe the disk or use a seed with
  `force_install: true` and `force_install_confirmation` (upstream fields).
- **Recovery key not retrieved** — the TUI warns until retrieved; retrieve it
  from the console/security API before a firmware update and store it offline.
  If TPM measurements changed and the recovery key is lost, data is
  unrecoverable (upstream design).
- **No network after `force_reboot`** — remove USB media; if the installer
  rebooted with USB attached, IncusOS sees the install-complete EFI variable
  and waits for media removal rather than reinstalling.
- **Boot log `Failed to create certificate "admin": Certificate already in
  trust store` / `Fallback HTTPS listener started`** — on OS/application
  version changes the baked-app installer resets `Initialized` and re-applies
  the `incus.yaml` preseed against persistent Incus state. Patch 0004 filters
  certificates already in the trust store and logs
  `Skipping already trusted preseed certificate`; verify
  `/os/1.0/applications/incus` reports `initialized: true` and the boot journal
  contains neither the error nor fallback-listener warning.
- **Update check S/MIME error** — the provider points at a server whose index
  is not signed by our update CA or the internal update server is not running.
  Configure `provider.yaml` (`server_url`, `update_ca`) as in `docs/updates.md`,
  publish with `publish:update`, and ensure the update-server guest serves
  `/os/`. Baked applications still start when the check fails.

## Build and test environment

- `mkosi` missing/wrong version: use the pinned builder toolchain
  (`docs/build.md`); upstream expects 27.x.
- `go: command not found`: ensure the environment PATH (the builder toolchain
  or `~/.local/go/bin` for a standalone user-local setup).
- `mkdir upload: no such file` from `generate-manifests`: upstream expects
  `<src>/upload/`; `publish_update.py` creates it.
- QEMU says "Unable to determine SecureBoot state": use OVMF secboot firmware
  (`scripts/test_e2e.py` does) and ensure `swtpm` is available (the test
  harness handles `~/.local/tools`).
- Test AP not starting: inspect `APLOG` lines in results or
  `/run/incusos-test/ap.log`; check `APSTATE` and confirm the seed has
  `probe.yaml` with `wifi_test: true`.
- Full QEMU run killed around 4 GiB RSS: it was launched in a 4 GiB-capped
  background worker scope; use `systemd-run --user --property=MemoryMax=16G`
  (`docs/testing.md`).

## Where things live

- Host config state: `/var/lib/incus-os/state.txt` (encrypted).
- iwd profiles: `/var/lib/iwd/*.psk` (0600).
- Seed partition: `/dev/disk/by-partlabel/seed-data` (raw tar, unencrypted;
  credentials scrubbed after first boot).
- Generated network files: `/run/systemd/network/20-wireless-wifi.network` plus
  upstream files.
- nftables: table `inet incus-osd` (incus-osd chains), plus Incus's own table
  for `homelab0` NAT.
- Update mirror: `out/update-mirror` (production) / `out/test-update-mirror`
  (test channel). On the appliance the signed mirror is served by the
  `update-server` guest at `http://10.10.0.3:8080/os`. Reconciliation does not
  restage it: re-run bootstrap or copy new files into
  `/srv/update-mirror/os` in `update-server`
  (`incus file push -p <file> atlas:update-server/srv/update-mirror/os/<path>`
  from a fish shell on the operator workstation).
