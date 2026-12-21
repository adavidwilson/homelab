# Final report — Custom Wi-Fi-enabled IncusOS appliance

## What was implemented

* **Patched IncusOS** pinned at upstream `lxc/incus-os`
  `464517a425e5e06992f4aa8e7ba1a450e34d06ef`, maintained as two patches
  (`patches/0001-wireless-iwd-network-and-seed-support.patch`,
  `patches/0002-build-adjustments-for-rootless-wifi-appliance.patch`) applied
  by `scripts/build.sh` to a clean upstream checkout.
* **Wi-Fi as a first-class interface**: `wireless` object (ssid/passphrase/
  hidden), wireless state reporting (kernel interface, iwd state, SSID,
  connected), `hwaddr: auto` portable selection of the single wireless device,
  90 s startup/apply association timeout, non-fatal boot when the AP is
  temporarily absent, wireless validation rules (SSID/passphrase limits, no
  bridge/ethernet options, no bond/VLAN membership), no bridge/veth/MAC-rename
  for wireless interfaces.
* **Architecture — one owner per layer**: iwd (Debian 3.12, enabled in image,
  `EnableNetworkConfiguration=false` pinned in `/etc/iwd/main.conf`) handles
  WPA2-PSK/WPA3-SAE association and reconnection only; **systemd-networkd**
  remains the single owner of IPv4 DHCP/static addressing, routes, DNS and
  NTP (same code path as wired interfaces). iwd profiles live in
  `/var/lib/iwd` (0600, encrypted root, preserved by initrd cleanup
  allowlist). Wireless `.network` files match on `MACAddress=`. A systemd
  drop-in for `iwd.service` removes the `After=network-pre.target` ordering
  that otherwise deadlocks when `incus-osd` (which runs
  `Before=network-pre.target`) restarts iwd during startup.
* **Provisioning**: `wifi.yaml` seed merged into network config
  (`network.yaml` can declare the Wi-Fi interface with `hwaddr: auto`,
  `addresses: [dhcp4]`, Tailscale UDP 41641 accept + drop-all firewall rules
  without any hardware-specific MAC). `services.yaml` enables Tailscale
  (port 41641, advertised route 10.10.0.0/24, accept_routes/DNS false).
  `install.yaml` unattended install (`force_reboot: true`, `target: nvme
  ≥50GiB`); strict Secure Boot + TPM by default; degraded template
  (`seed/templates/install-degraded.yaml`) provided for firmware that cannot
  enroll custom keys.
* **Credential scrubbing**: after successful first-boot apply, `wifi.yaml` is
  deleted from the installed seed partition, passphrases are stripped from
  `network.*` and the Tailscale `auth_key` from `services.*`. Verified by unit
  tests (real tar-in-partition file) and the in-guest probe.
* **Firewall hardening**: nftables input chain drops TCP 8443 on every
  interface except `lo`/`tailscale0` (management API/UI only on tailnet or
  loopback); DHCPv4/v6 client replies added to the baseline accept rules;
  per-interface rules applied to the real kernel `wlan0`; forward filtering
  handles wireless devices.
* **Guest topology**: Incus default NAT bridge `incusbr0` retained
  (`incus.yaml` `apply_defaults: true`), hosts containers/VMs with DHCP, DNS,
  outbound IPv4 via host NAT through `wlan0`; no Wi-Fi bridging. Guest access
  from tailnet via advertised `10.10.0.0/24` route (approval manual).
* **Build tooling (rootless)**: `scripts/build.sh` clean-checkout reproducible
  build from pinned upstream + patches; `scripts/build_debs.py` builds
  `initrd-utils`/`microcode-metapackage` without debhelper; `scripts/gpt.py`
  converts raw GPT image to a 2048-byte-sector GPT ISO without root preserving
  partition offsets/GUIDs; `scripts/inject_seed.py` writes seeds; personal
  signing key chain stored in `keys/incusos/` (gitignored) and reused across
  builds. Base image skips NVIDIA kernel modules, Sphinx docs rendering and
  unneeded app subimages; `app-build` filtered via `INCUSOS_IMAGES`.
* **Provisioning/deploy tooling**: `scripts/make_seed.py` (base/test-wired/
  test-wifi/real modes; secrets never printed; placeholder refusal);
  `scripts/make_site.py` (one-USB site image with embedded seed, or public
  base image + separate FAT `SEED_DATA` USB); `scripts/publish_update.py`
  (generate-manifests + image-publisher sync signed with update-E1/root-E1
  chain, reproducible gzip/zip); `scripts/gen_admin_cert.sh`.
* **Testing**: unit tests (`tests/test_project.py`, Go tests incl. new
  wireless/seed/iwctl/ tar-helper tests), `scripts/validate_project.sh`,
  QEMU/OVMF(Secure Boot)/swtpm E2E harness `scripts/test_e2e.py` with a
  test-only in-guest probe and mac80211_hwsim/hostapd/dnsmasq simulated AP
  (`test/overlay`, only in `--test` images).
* **Documentation**: README + docs/architecture.md, network.md, security.md,
  provisioning.md, build.md, updates.md, testing.md, hardware.md,
  troubleshooting.md, guests.md, seed/templates/*.

## What was successfully tested

* `scripts/validate_project.sh`: **22/22 checks passed** on the final tree
  (patch application, Go build/unit tests, gofmt, patch assertions, seed
  hygiene, raw/ISO GPT verification, empty public seed partition, wireless
  packages in manifest, no hostapd in production manifest, **UKI signature
  verified against `keys/mkosi.crt` with `sbverify`**).
* **Clean production build** via `scripts/build.sh --version 202612211750`
  succeeded end-to-end from a fresh upstream clone (`out/images/incusos-wifi-
  202612211750.{img,iso}`, logs in `out/logs/`).
* **QEMU E2E wired** (final test image `202612211739-test`, 19/19 checks,
  2 boots, 0 failures, 154 s): Secure Boot keys auto-enrolled from Setup Mode
  and Secure Boot enabled; TPM 2.0 (swtpm) LUKS unlock; unattended USB→NVMe
  install with USB detach on `IncusOSInstallComplete`; DHCP/DNS/HTTP;
  firewall management-port restriction; Incus app installed from the custom
  signed update mirror; `incusbr0` + alpine container DHCP/DNS/NAT/HTTP via
  Incus; reboot persistence; clean poweroff. (Earlier wired run on
  `202612211631-test` also passed 19/19; the final image was re-run to cover
  the later fixes.)
* **QEMU E2E Wi-Fi** (test image `202612211739-test`, seed `test-wifi`,
  WPA2-PSK, 43/43 checks, 2 boots, 0 failures, 230 s): simulated AP via
  mac80211_hwsim + hostapd + dnsmasq in a netns, with a second QEMU NIC moved
  into the netns as uplink NAT; association, SSID, DHCPv4, default route,
  DNS, outbound HTTP; firewall rules; **AP outage recovery** (hostapd killed →
  API state disconnected → restarted → reconnected + DHCP + gateway +
  `wifi_state_after_recovery`); secret not in journal; seed `wifi.yaml`
  scrubbed and network passphrase stripped; iwd profile mode 600; LAN ICMP
  reachable while `:8443` blocked from AP netns; Incus app installed from the
  signed custom mirror; container on `incusbr0` got IPv4, DNS, outbound HTTP
  and ping through host NAT → wlan0 → simulated AP → slirp; reboot persistence
  with all checks repeated; clean poweroff.
* **Update signing/index verification**: `openssl smime -verify -CAfile
  root-E1.crt` on `index.sjson` succeeded; guest's S/MIME verification of our
  provider index succeeded and installed the `incus` application (both wired
  and Wi-Fi E2E).
* **Seed hygiene**: base/test seeds contain no real secret files; production
  base image seed partition verified empty; test-only hostapd absent from
  production manifest; iwd/firmware-iwlwifi/wireless-regdb present.

## What remains untested / needs manual work

* **Physical N100 hardware**: actual Wi-Fi chipset/firmware load and WPA2/WPA3
  behavior, firmware Secure Boot Setup Mode/custom key enrollment, physical
  TPM 2.0/Intel PTT sealing, i915/Quick Sync GPU firmware, USB boot
  compatibility, performance/power. QEMU with mac80211_hwsim is a simulation,
  not proof for the target NIC.
* **WPA3-SAE E2E run**: SAE is supported by iwd and a test AP mode is
  implemented (`TEST_AP_SAE=1` seed) but was not executed in this iteration;
  hardware SAE support must be verified on the N100.
* **Tailscale on real tailnet**: not exercised in QEMU (auth key/route
  approval); unit/seeding logic and firewall port 41641 rule are in place.
* **Full OS A/B update staging/activation/rollback**: publish script supports
  full OS artifacts (`--no-os` was used for app-only mirror in wiring tests);
  a two-version OS update + rollback test was not run. `incus` app install
  from the signed provider was verified.
* **Site real ISO with real credentials**: current `secrets/` contain
  placeholders (refused by `make_seed.py --mode real` without
  `--allow-placeholder`, verified). `scripts/make_site.py` was exercised with
  `--allow-placeholder` to produce `out/deploy/atlas-placeholder.iso`
  (one-USB embedding) and `out/deploy/atlas-placeholder-separate.iso` +
  `atlas-placeholder-separate-seed.img` (base image + FAT `SEED_DATA` USB),
  but these contain placeholder Wi-Fi/Tailscale values and must not be
  deployed until real credentials and `site.env` are provided and the site
  image rebuilt. `out/images/incusos-wifi-202612211750.{img,iso}` are the
  public base images (empty seed partition, verified).
* **Guest provisioning automation**: Hermes VM, Caddy+deSEC, backups are
  documented designs/templates only; no `provision_guests` script was
  implemented.
* **Wired E2E on the final test image** passed 19/19 (see above); **Secure
  Boot key update tarball** publishing/recovery media are not implemented.

## Known limitations

* Custom personal key chain (`TestOS` CNs from upstream test scripts) means
  upstream update channels cannot be trusted; a custom signed update mirror
  must be run (`docs/updates.md`). Upstream updates will not preserve custom
  changes in any case.
* GPU/NVIDIA app images not built; Quick Sync may need GPU firmware sysext
  later.
* Single-USB site image carries plaintext Wi-Fi PSK/Tailscale auth key in its
  seed partition (scrubbed on installed disk after first boot); use the
  separate `SEED_DATA` USB flow for better hygiene.
* IPv6 on the wireless uplink is not configured (IPv4 primary); Incus ULA on
  incusbr0 is independent.
* `auto_reboot`/maintenance windows designed per docs; host rollback does not
  roll back guest data.
* Not committed/pushed to any remote at the time of writing (local `incus`
  branch commit).

## Security compromises

* If firmware cannot enroll custom Secure Boot keys, the degraded
  `missing_secure_boot` seed disables Secure Boot (TPM/LUKS still required);
  explicit template and documentation provided, not default.
* Test images include hostapd/dnsmasq/mac80211_hwsim and a root probe; they
  must not be deployed on hardware (production manifest validated to exclude
  them).
* Single-USB site seed exposure as above.
* `secrets/` exists locally (gitignored, mode 700); `keys/` (gitignored,
  private keys) must be backed up securely.

## Required manual steps

1. Provide real credentials (`secrets/wifi-ssid`, `secrets/wifi-password`,
   `secrets/tailscale-authkey`, `secrets/desec-token` for later Caddy work),
   `site.env` (`SITE_HOSTNAME`, `SITE_TIMEZONE`, `LAB_DOMAIN`,
   `UPDATE_SERVER_URL`), and host the signed update mirror.
2. Build site image with `scripts/make_site.py --mode real ...` (or
   `--separate-seed` with two USB sticks).
3. Firmware: UEFI boot, TPM 2.0/PTT enabled, Secure Boot Setup Mode/custom
   keys (or degraded seed), USB boot selection.
4. Boot USB; wait for install reboot; retrieve LUKS recovery key from console;
   approve Tailscale route `10.10.0.0/24`; verify hardware checks in
   `docs/hardware.md`; configure Caddy/deSEC and Hermes VM per
   `docs/guests.md`; set up guest backups.
5. For long-lived operations: back up `keys/incusos/` offline, rotate
   single-use Tailscale auth key, rotate Wi-Fi PSK if install media was
   exposed.

## Suitability for deployment on the target N100

**Conditional.** The software path is implemented, builds reproducibly
rootless, and passes comprehensive QEMU E2E tests including Secure Boot
auto-enrollment, TPM+LUKS, unattended install, WPA2 Wi-Fi operation, firewall
isolation, AP outage recovery, signed custom update channel and guest NAT.
Before relying on it, perform the physical N100 validation checklist in
`docs/hardware.md` (Wi-Fi chipset/firmware, Secure Boot setup-mode support,
TPM sealing, USB boot) and run a real OS update/rollback test on test
hardware. With those checks and real credentials/update server in place, it is
suitable for the personal Wi-Fi-only IncusOS appliance; it is not yet
validated on physical hardware in this environment.
