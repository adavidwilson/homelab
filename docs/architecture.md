# Architecture and upstream analysis

Pinned upstream: [`lxc/incus-os`](https://github.com/lxc/incus-os) commit
`464517a425e5e06992f4aa8e7ba1a450e34d06ef` (see `upstream.lock`).

## How upstream IncusOS works

1. **Physical interface discovery.** `incus-osd` enumerates netlink links and
   `/sys/class/net`. Non-virtual physical interfaces are renamed with udev
   `.link` files (e.g. `_p<mac-without-colons>`) and wrapped by a per-interface
   bridge (`_v<name>`) plus veth pair for Ethernet-like devices. Every physical
   interface is assumed to support transparent L2 bridging/renaming.
2. **systemd-networkd.** IncusOS generates `.network`/`.netdev`/`.link` files
   under `/run/systemd/network` (see `internal/network/networkd.go`:
   `generateNetworkFileContents`, `generateNetworkConfiguration`) and restarts
   `systemd-networkd`. DHCPv4/DHCPv6, static addresses, routes, DNS
   (`systemd-resolved`), NTP and firewall rules are all driven from
   `SystemNetworkConfig` in the encrypted state file.
3. **No wireless support upstream.** There is no iwd, wpa_supplicant, wireless
   kernel firmware package, or wireless configuration type. A Wi-Fi-only
   machine ends up with no usable configured interface; startup fails the
   "zero IP addresses are configured" / network-online checks.
4. **Wireless components available.** Debian 13 (trixie) provides iwd 3.12 with
   `EnableNetworkConfiguration` (default **false**) and built-in netconfig.
   `wpa_supplicant` is also in Debian but offers no integration advantage here.
   **Decision: iwd** because it has a small config surface, profiles in a
   single state directory, WPA2/WPA3-SAE support, automatic reconnection and a
   convenient `iwctl` status CLI; upstream IncusOS has no existing wireless
   component to reuse. We explicitly keep `EnableNetworkConfiguration=false`:
   **iwd owns L2 association only; systemd-networkd remains the single L3
   owner** (same DHCP/DNS/route code path as wired interfaces). This avoids two
   daemons competing for addresses and requires no rewrite of IncusOS's
   networkd/resolved/timesyncd plumbing.
5. **Install seed and first-boot provisioning.** The install media carries a
   `seed-data` partition containing a tar archive of YAML/JSON files
   (`install`, `network`, `applications`, `incus`, `services`, `update`,
   `provider`, …). An external disk labelled `SEED_DATA` (partition or
   filesystem label) takes precedence and its files are copied to the target
   seed partition after install. `install.yaml` drives unattended install
   (`force_reboot`, target selectors, security degraded flags). After install,
   `CleanupPostInstall` deletes `install.*` and merges external seed files.
6. **Baked applications.** The custom build bakes the signed `incus.raw`
   sysext and the signed `gpu-support.raw` sysext into the seed-data partition
   behind the 16 MiB seed tar area (length-prefixed JSON header at 16 MiB;
   artifacts stored back to back from 64 MiB with SHA-256 digests). On first
   boot `incus-osd` installs and verifies both before the startup update check,
   so Incus API availability and the GPU support extension (Intel/AMD GPU
   firmware and kernel modules) do not depend on an external update server. No
   bootstrap service, repo snapshot, or secret is baked into the image.
7. **Networking during install and later boots.** Install runs from the live
   image (no network needed when the seed is local). On installed boots,
   `ApplyNetworkConfiguration` validates the stored config, generates networkd
   config, applies nftables, restarts networkd/resolved, waits for
   `waitForNetworkOnline`, checks DNS/NTP, and updates API state. API network
   changes use the same path with a confirmation timeout and rollback.
8. **Management API.** `incus-osd` exposes an HTTPS API on port 8443 (proxied
   by the Incus app under `/os`; Tailscale connects to
   `https+insecure://localhost:8443`). The API is mTLS/client-certificate based.
   On first boot the daemon can extract trusted certificates from the primary
   app preseed (`incus.yaml` preseed certificates) for the local listener.
9. **Usable management connection.** Upstream determines online status with
   `systemctl`/networkd state and `RequiredForOnline`; if no interface comes
   online, startup returns errors and `incus-osd` exits/retries. There is no
   notion of "associated but temporarily no DHCP".
10. **Updates.** Signed A/B images: ESP + two root/usr slots + verity; an
   update index (`index.json.sjson`) signed by the update CA is fetched from
   the configured provider (`provider.yaml`, channel in `update.yaml`),
   verified, downloaded, verified against the usr hash, staged and activated
   on reboot. Custom builds therefore need a custom update channel because
   the update CA and UKI signing keys are embedded from our personal key set.
11. **Custom builds/signing.** Upstream's build is mkosi + Go, with `signing`
    of UKIs via `mkosi.crt/key` (Secure Boot db) and self-signed update/verity
    certs generated by `scripts/test/generate-test-certificates.sh` during
    local builds (`make build`, root required for loop devices in the upstream
    Makefile). `mkosi.conf` builds several sysext app images; `app-build`
    produces their manifests. Our build suppresses unneeded subimages and
    NVIDIA kernel-module builds, and uses rootless tooling (see `docs/build.md`).

## Local modifications (files and purpose)

All changes live in `patches/` (applied to the pinned upstream tree by
`scripts/build.sh`). See `patches/*.patch` for the exact diff.

### `0001-wireless-iwd-network-and-seed-support.patch`

| File | Change |
|---|---|
| `incus-osd/api/system_network.go` | `Wireless *SystemNetworkWireless` on `SystemNetworkInterface`; `SystemNetworkWirelessState` on interface state (interface device, state, SSID, connected). |
| `incus-osd/api/seed/wifi.go` (new) | `Wifi`/`WifiInterface` seed schema (`name`, `hwaddr`, `ssid`, `passphrase`, `hidden`). |
| `incus-osd/internal/network/wireless.go` (new) | iwd profile naming/escaping/writes in `/var/lib/iwd` (0600); iwd start/restart; MAC↔kernel device resolution; `hwaddr: auto`; `iwctl station` status parsing; association wait (`WirelessStartupTimeout`/`WirelessApplyTimeout` = 90 s); `wirelessDeviceByMAC`, `HasWireless`, exported `InterfaceDeviceName` for callers outside the package (TUI). |
| `incus-osd/internal/tui/tui.go` | TUI footer `Network configuration` resolves logical wireless config names (e.g. `wifi`) to the kernel wireless device (`wlan0`) via `InterfaceDeviceName` before checking `/sys/class/net` and querying `GetIPAddresses`; previously Wi-Fi IPs were skipped because `/sys/class/net/wifi` does not exist, leaving the footer blank. |
| `incus-osd/internal/network/networkd.go` | Wireless interfaces skip bridge/veth creation, MAC-based renames and link/netdev files; generated `.network` matches the interface MAC (`MACAddress=` for wireless, `PermanentMACAddress=` for wired; iwd/networkd split); `resolveMACs` resolves `auto`; startup tolerates missing association/network with warnings and continues; DNS/NTP checks skipped with a warning when wireless isn't ready; state reporting uses the kernel wireless device and live iwd state; validation rejects bonds/VLANs using wireless interfaces; old-config diff never deletes the physical wireless device. |
| `incus-osd/internal/network/networkd_validate.go` | Validation for wireless interfaces (SSID ≤ 32 bytes, passphrase 8–63 chars, no bridge/ethernet options, no bond/VLAN membership). |
| `incus-osd/internal/network/network_templates.go`, `templates/network-common.txt` | Template variable for `Type: wireless` matched by MAC. |
| `incus-osd/internal/network/wireless_test.go` (new) | Unit tests for profile encoding/escaping, generated network file, validation/exclusions, `HasWireless`. |
| `incus-osd/internal/seed/wifi.go` (new) | Read `wifi.yaml`, merge into network config (create interface with DHCPv4 + `hwaddr: auto` if missing; reject conflicting SSID); scrub credentials from target seed partition (`wifi.yaml` deleted, passphrases removed from `network.yaml` JSON/YAML; Tailscale `auth_key` removed from `services.yaml` only after the services seed has been applied and persisted into encrypted state). |
| `incus-osd/internal/seed/network.go` | Expose seed application hook/merge path for Wi-Fi credentials. |
| `incus-osd/internal/seed/wifi_test.go` (new) | Unit tests for seed merge, YAML/JSON passphrase stripping. |
| `incus-osd/internal/state/struct.go` | `WifiSeedScrubbed` persisted flag. |
| `incus-osd/cmd/incus-osd/main.go` | Longer network timeout (90 s) when wireless is configured; apply Wi-Fi seed before applying network config; scrub Wi-Fi/network seed after successful network apply; scrub services seed after the services seed has been applied and saved. |
| `incus-osd/internal/rest/api_system_network.go` | Return wireless state, apply seed merge on API network updates; preserve wireless validation errors. |
| `incus-osd/internal/nftables/nft.go` | Skip wireless devices in MAC filters/renames; add global API restriction rule (`tcp dport 8443` allowed only `lo`/`_tailscale0`, plus the management guest exception on `homelab0` at `10.10.0.2`); allow DHCPv4/v6 client reply baseline; per-interface wireless input rules; forward filtering for wireless. |
| `incus-osd/cmd/initrd-utils/cleanup.go` | Preserve `/var/lib/iwd` across root cleanup (like `/var/lib/tailscale`). |
| `mkosi.images/base/mkosi.conf.d/03-core-packages.conf` | Install `iwd`, `firmware-iwlwifi`, `wireless-regdb`. |
| `mkosi.images/base/mkosi.extra/usr/lib/systemd/system-preset/00-incus-os.preset` | Enable `iwd.service`. |
| `mkosi.images/base/mkosi.extra/etc/iwd/main.conf` (new) | `EnableNetworkConfiguration=false` (architecture pin; networkd owns L3). |
| `mkosi.images/base/mkosi.extra/usr/lib/systemd/system/iwd.service.d/10-incusos.conf` (new) | Drops Debian iwd's `After=network-pre.target` (resets `After=`) and orders iwd `Before=network-pre.target`, avoiding a systemd start-job deadlock when `incus-osd` (which runs `Before=network-pre.target`) restarts `iwd.service` during startup. |
| `incus-osd/internal/network/templates/network-common.txt` | Wireless `.network` files match on `MACAddress=` (not `PermanentMACAddress=`) for compatibility with wireless drivers that do not expose a permanent MAC via ethtool. |

### `0002-build-adjustments-for-rootless-wifi-appliance.patch`

| File | Change |
|---|---|
| `app-build/build-applications.py` | `INCUSOS_IMAGES` env allowlist limits which app images/artifacts are built (default upstream behaviour when unset). `INCUSOS_SKIP_APPS` drops individual applications from the selected images (used to skip `nvidia-driver` and `nvidia-open-gpu-kernel-modules` in the gpu-support image). |
| `mkosi.images/base/mkosi.conf.d/01-kernel-nvidia.{conf,sh}` (deleted) | Skip the NVIDIA open kernel-module build (Intel-only target, no NVIDIA hardware). The gpu-support image is still built by default; its base-gpu-modules copy contains the in-kernel i915/xe/amdgpu/nouveau/ivpu modules, without `updates/nvidia`. |
| `mkosi.images/base/mkosi.postinst.d/30-install-doc.sh` | Skip copying Sphinx output when `doc/html` was not built. |
| `scripts/inject-secure-boot-vars.sh` | Drop root requirement; require `mcopy` instead (rootless mtools works). |

### `0003-baked-incus-app.patch`

| File | Change |
|---|---|
| `incus-osd/cmd/incus-osd/main.go` | Call `applications.EnsureBakedApplications` before `RefreshExtensions` and the startup update check. |
| `incus-osd/internal/applications/baked.go` (new) | Copy the baked `incus.raw` and `gpu-support.raw` sysexts from seed-data, verify them, install each under the running release and link it into system extensions. An artifact absent from the baked header is skipped. |
| `incus-osd/internal/seed/baked.go` (new) | Read the length-prefixed JSON header at seed offset 16 MiB and copy the artifacts (offset/size per file, stored back to back from 64 MiB) with SHA-256 verification. |
| `incus-osd/internal/nftables/nft.go` | Allow the management guest (`iifname homelab0 ip saddr 10.10.0.2 tcp dport 8443 accept`) before the API drop rule. |
| `mkosi.repart/01-seed-data.conf` | Enlarge the seed-data partition from 100 MiB to 2 GiB for the baked artifact. |

### `0004-skip-existing-preseed-certificates.patch`

| File | Change |
|---|---|
| `incus-osd/internal/applications/app_incus.go` | Before `ApplyServerPreseed`, drop any preseed certificates whose PEM fingerprint is already present in the Incus trust store (logging `Skipping already trusted preseed certificate`). Baked-app version changes reset `Initialized`, so the seed preseed is re-applied against persistent Incus state; otherwise `CreateCertificate` fails with `Certificate already in trust store`, initialization never completes, and the fallback HTTPS listener warning appears every boot. |

### Project-side (not upstream patches)

`test/overlay/` (probe + mac80211_hwsim hostapd/dnsmasq AP simulator) is only
copied into **test builds** by `scripts/build.sh --test`; production images do
not contain it (validated by manifest/probe absence checks). `test/overlay`
itself is versioned in this repository, not as an upstream patch.

`scripts/inject_baked_incus.py` writes the baked-app header plus `incus.raw`
and `gpu-support.raw` into the image's seed-data partition on every build.

## Service provisioning layer

* `config/homelab.yaml` is the authoritative guest and HTTP-service catalog.
* `scripts/render_config.py` renders OpenTofu variables, the Ansible inventory,
  per-guest nftables rules and Caddy routes from the catalog.
* `tofu/` manages the `homelab0` network and service guests (all unprivileged
  LXC containers plus the Hermes VM).
* `ansible/` owns guest configuration roles and the bootstrap/finalize
  playbooks.
* `scripts/bootstrap.sh` is a thin operator wrapper around the shared OpenTofu
  root and Ansible playbooks; `scripts/reconcile.py` runs the same apply loop
  from the management guest on a timer.

## Security model impact

See `docs/security.md` for the full breakdown. Summary: Secure Boot, TPM
measured boot, LUKS encryption, A/B transactional updates, signed update
verification and mTLS API are preserved. The new code paths are (a) iwd
profiles and network config in the encrypted state, (b) untrusted seed
credentials merged then scrubbed, (c) an added nftables default-deny for the
management port on all non-tailnet/non-loopback interfaces. The main
redactions from upstream are the skipped NVIDIA kernel-module/userland build
and other app images, the omitted Sphinx docs in the image (no security
effect), and the QEMU test-only overlay in test builds.
