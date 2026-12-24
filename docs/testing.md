# Testing

Three tiers exist; everything except the physical N100 hardware check runs on
the rootless builder. The canonical entry points are mise tasks
(`./bin/mise run test`, `test:e2e`, `test:e2e:bootstrap`, `test:e2e:tailnet`,
etc.); the script names below identify the implementation harnesses invoked by
those tasks.

## 1. Host-side validation (`./bin/mise run test` / `scripts/validate_project.sh`)

Runs without building an image or needing hardware:

* `bash -n` on all scripts, `python3 -m py_compile`, Python unit tests
  (`tests/test_project.py`):
  * GPT raw→ISO conversion preserves partition labels, type/unique GUIDs,
    byte offsets/sizes and data; header/backup CRCs verified;
  * seed injection/reading at 512-byte and 2048-byte sector sizes;
  * seed rendering modes (`base`, `test-wired`, `test-wifi`, `real`),
    no real secrets in base/test seeds, base seed contains no site files,
    placeholder refusal, real seed field/shape assertions, `0600` permissions.
* Clones/uses a cached upstream bare mirror, creates a clean worktree at the
  pinned commit, checks all patches apply, applies them, then runs:
  `go build ./...`, `go test ./internal/network ./internal/seed
  ./internal/nftables ./internal/rest ./api/...`, plus `gofmt -l` check and
  assertions on patched content (iwd package/preset, `var/lib/iwd` allowlist).
* Static assertions on the current build tree (if present): package manifest
  contains `iwd`, `firmware-iwlwifi`, `wireless-regdb`; production manifest
  contains **no** `hostapd`; raw and ISO GPT verified with identical
  labels/offsets/GUIDs; production image seed tar area is empty and the baked Incus app header is present; public UKI
  signature verifies with `sbverify --cert keys/mkosi.crt` when `sbverify` is
  available.
* `--e2e` additionally runs the QEMU tests below.

**Reference run result:** 27 passed, 0 failed (sequential application of all
three patches, Go build/unit tests, gofmt, patch assertions, seed hygiene,
GPT/raw→ISO checks, baked Incus app header, wireless package manifest checks,
no test-only hostapd in the production manifest, and UKI signature check).

## 2. QEMU install/boot/Wi-Fi E2E (`scripts/test_e2e.py` + test image probe)

The **test image** (`scripts/build.sh --test`) differs from production only by
`test/overlay/` (in-guest probe service + mac80211_hwsim/hostapd/dnsmasq AP
simulator) and six test-only packages (`bash`, `dnsmasq-base`, `hostapd`,
`iputils-ping`, `iw`, `jq`). Production images are validated to not contain
these.

The harness builds a real disk-level simulation:

* QEMU q35 + KVM, 4 vCPU/4 GiB, OVMF Secure Boot firmware
  (`OVMF_CODE_4M.secboot.fd` + blank `OVMF_VARS_4M.fd`), **swtpm TPM 2.0**.
* Install media: the raw image with a test seed injected, attached as USB
  storage (`bootindex=1`); target: blank 60 GiB raw disk as QEMU NVMe
  (`bootindex=2`).
* On first boot in firmware Setup Mode, systemd-boot enrols our personal
  Secure Boot keys from `\loader\keys\auto` and reboots; Secure Boot is then
  **enabled** (no degraded `missing_secure_boot` flag is used in test seeds).
* Harness polls OVMF variables for `IncusOSInstallComplete` (UTF-16LE search in
  `ovmf_vars.fd`), then removes the USB via QMP `device_del` so the installed
  NVMe disk boots.
* Installed system boots with Secure Boot on + TPM -> LUKS unlock; network
  config comes from the seed; the baked signed `incus.raw` sysext in the
  seed-data partition is installed by `incus-osd` before the startup update
  check, so the E2E run does not require an update server. The signed update
  channel path is exercised separately against the appliance's own
  `update-server` guest in the combined bootstrap + update/rollback test
  (section 4).
* The in-guest probe waits for `/run/incus-os/unix.socket` and
  `system_is_ready=true`, runs checks, appends TAP-style `RESULT <name>
  PASS|FAIL` lines (plus diagnostics) to `/boot/incusos-test-results.txt` on
  the ESP, requests a reboot (boot 1) and finally a clean poweroff (boot 2).
  The harness reads the ESP with mtools after QEMU exits and asserts the
  required check set, `BOOT` 2, `DONE`, and zero failures.

### Wired baseline (`--mode wired`, seed `test-wired`)

Virtio NIC MAC `52:54:00:12:34:56` directly on the host (QEMU user-network
10.0.2.0/24); seed interface `mgmt`, DHCPv4.

Reference result on the final test image `202612221600-test` (with baked
`incus.raw` + `gpu-support.raw`): **PASS — 19/19 checks, 2 boots, 0 failures,
173.6 s** (earlier runs on `202612221400-test` and `202612211739-test` also
passed 19/19):

* `api_network_state`, `default_route` (`_vmgmt via 10.0.2.2`),
  `gateway_reachable`, `host_dns`, `host_outbound_http` (code 200),
  `fw_mgmt_tailnet_only`;
* Incus app installed (baked sysext); `incus_incusbr0`,
  `incus_container_running`, `guest_ipv4` (10.80.252.63),
  `guest_gateway`, `guest_nat_outbound`, `guest_dns`, `guest_outbound_http`
  via an `images:alpine/3.21` container on `incusbr0`;
* boot 2 re-checks network and powers off cleanly.

### Wi-Fi E2E (`--mode wifi`, seed `test-wifi`)

QEMU has no physical Wi-Fi, so the test image creates a realistic simulated
setup **inside the VM** before `incus-osd` starts:

* `incusos-test-ap.service` runs `ap-setup.sh` (`Before=incus-osd.service`,
  `DefaultDependencies=no`): loads `mac80211_hwsim radios=2`, creates a network
  namespace `aptest`, moves phy1 (second radio) and QEMU's secondary uplink
  NIC (`52:54:00:aa:bb:cc`, moved to `uplink` in the netns with 10.0.2.15/24 +
  default via 10.0.2.2 + NAT) into it, and starts **hostapd** (WPA2-PSK by
  default; WPA3-SAE when `probe.yaml` has `ap_sae: true`) plus **dnsmasq**
  (DHCP 192.168.50.100–200, DNS forwarding to 10.0.2.3) in the netns. The root
  namespace therefore sees exactly one wireless device (`wlan0`), like a real
  Wi-Fi-only host.
* The seed's `network.yaml` uses `hwaddr: auto`, DHCPv4, deny-all except
  Tailscale UDP 41641; `wifi.yaml` has SSID `incusos-test` / PSK
  `incusos-test-psk`; the probe attempts association, IP, default route, LAN
  ICMP reachability, **LAN :8443 isolation** (curl from AP netns must fail),
  firewall rules, secret absence from journal/seed, iwd profile permissions,
  **AP outage recovery** (probe kills hostapd, waits for disconnect, restarts
  and waits for reconnect + DHCP + gateway), then guest container NAT/DNS/HTTP
  through the Wi-Fi path, reboot persistence, and second-boot connectivity.

Reference result on the final test image `202612221600-test` (with baked
`incus.raw` + `gpu-support.raw`; earlier `202612221400-test` and
`202612212000-test` also passed): **PASS — 43/43 checks, 2 boots, 0 failures,
284.6 s**:

* boot 1: API/network state, route/DNS/HTTP via `wlan0` → `192.168.50.1`,
  `wifi_associated` (ssid `incusos-test`, API state `connected`),
  `wifi_ipv4` (192.168.50.183/24), `fw_wifi_input_rules`, secret absence,
  `seed_wifi_scrubbed`, `seed_network_passphrase_scrubbed`,
  `iwd_profile_perms` (600), `lan_icmp` PASS + `lan_mgmt_blocked` PASS
  (from the AP netns, ICMP to the client works while HTTPS :8443 is blocked),
  `wifi_outage_recovery` PASS (hostapd killed → disconnected → restarted →
  reconnected + DHCP + gateway) and `wifi_state_after_recovery` PASS, then
  `incus_incusbr0`, `incus_container_running`, `guest_ipv4`,
  `guest_gateway`, `guest_nat_outbound`, `guest_dns`, `guest_outbound_http`
  all PASS through the simulated Wi-Fi path;
* boot 2 (persistence): all network/Wi-Fi/firewall/LAN checks PASS again,
  probe powers off cleanly.

Development E2E iterations exposed and fixed these real issues (each is
covered by the final code/rebuild):

1. `iwd.service` (Debian) is ordered `After=network-pre.target` while
   `incus-osd` runs `Before=network-pre.target`; the synchronous
   `systemctl restart iwd` from `prepareWireless` deadlocked against that
   ordering. Fixed with a packaging drop-in
   `iwd.service.d/10-incusos.conf` that drops `After=` and orders iwd
   `Before=network-pre.target`.
2. The test AP unit's `ConditionPathExists=` on the seed partition symlink
   could skip the AP unit early in boot; replaced by an in-script wait. The AP
   setup script also picked the wrong interface inside the netns (the uplink
   NIC instead of wlan1), used invalid nft syntax (`masq` vs `masquerade`),
   failed because `dnsmasq-base` has no `dnsmasq` user and `/var/lib/misc`
   doesn't exist in the image (fixed with `user=root` and a leasefile under
   `/run/incusos-test`). Diagnostics are written to `/run/incusos-test/ap.log`
   and copied into the results file (`APLOG`/`APSTATE`/`IWCTL_DEVICES` lines).
3. `iwctl station show` output format in iwd 3.12 is aligned columns without
   colons (`State                 connected`) rather than `State: connected`;
   the original parser in `getWirelessStationInfo` returned empty state/SSID,
   making API state report `connected=false` even while associated. Regexes now
   accept both formats (unit-tested) and the probe checks association/SSID via
   the IncusOS API state.
4. Wireless `.network` files matched `PermanentMACAddress=`; changed to
   `MACAddress=` for wireless (drivers such as mac80211_hwsim do not expose a
   permanent MAC via ethtool, and iwd/wpa_supplicant do not randomize the MAC
   in this profile).
5. Seed scrubbing (`ScrubWifiSeed`) silently did nothing because the tar
   helpers called `tar -f <partition> -tf` / `-xOf` (second `-f` without an
   argument makes GNU tar exit 2). Fixed to `tar -tf <partition>` and
   `tar -xOf <partition> <file>`; `wifi.yaml` removal, network passphrase
   stripping and services auth-key stripping are now unit-tested against a
   real tar-in-partition file and confirmed by the probe
   (`seed_wifi_scrubbed PASS`).

### What these tests establish vs. what still needs the N100

Established in QEMU: patched image builds and boots with Secure Boot enabled
after auto-enrolment; TPM 2.0 sealing/unsealing across reboots; unattended
install from USB to NVMe; seed merge + scrub; iwd association against a WPA2
(and optionally WPA3) AP; networkd DHCP/DNS/routes over the wireless device;
firewall rules incl. API isolation; AP outage recovery; Incus app install from
the signed custom channel; container DHCP/DNS/NAT/HTTP; reboot persistence;
clean poweroff. Also: the local update publish path (`image-publisher sync`
signing with `update-E1` + `root-E1` chain, verified by the guest's S/MIME
check).

**Not established** by QEMU: support for the actual Wi-Fi chipset in the N100
(firmware files/regulatory db/driver behaviour, WPA3-SAE support of that NIC,
RF/regulatory issues), firmware Secure Boot key enrollment on that specific
BIOS, physical TPM 2.0/Intel PTT sealing, Quick Sync/i915 GPU firmware,
performance/power, and true USB media removal timing. See
`docs/hardware.md`.

Test AP WPA3 mode: `TEST_AP_SAE=1 python3 scripts/make_seed.py --mode test-wifi`
renders a probe with `ap_sae: true`; the AP simulator then configures hostapd
`wpa_key_mgmt=SAE`, `ieee80211w=2`; iwd connects using the same PSK in its
profile as WPA3-SAE. (Hardware/software support for SAE in the target NIC
still needs hardware validation; mac80211_hwsim in this kernel supports it.)

## 3. Update-channel tests

`scripts/publish_update.py --version <VER>` builds a reproducible zip and runs
upstream's `generate-manifests` + `image-publisher sync`, signed with
`certs/cas/update-E1.key` / `update-E1.crt` / chain `root-E1.crt`, tagged
`custom`. The resulting mirror (`index.json`, `index.sjson`, `index.html`,
`<ver>/x86_64/*.gz`, `update.json`) is served over HTTP. Verified so far:

* index S/MIME verifies against the embedded root CA with the expected
  `update-E1` intermediate;
* the host downloads and verifies the signed index from its own
  `update-server` guest (`http://10.10.0.3:8080/os`), stages the OS update,
  downloads the `incus` and `gpu-support` applications from it, and boots the
  new slot (combined bootstrap + update/rollback E2E, section 4); the index
  body checks (custom channel, `updates`) and S/MIME envelope are also checked
  in the full-deployment E2E.

The A/B OS update path — staging, reboot, gpu-support activation, rollback to
the backup slot and return to the new slot — is covered by section 4. The
update policy, maintenance window and rollback design are documented in
`docs/updates.md`.

## 4. Combined bootstrap + update/rollback E2E (`scripts/test_bootstrap_e2e.py`)

`scripts/test_bootstrap_e2e.py` can run the A/B OS update, gpu-support update
and rollback sequence on top of a verified core operator bootstrap, with the
signed test mirror served by the appliance's own `update-server` guest (no
helper HTTP server on the builder). The harness needs the Incus client binary
on `PATH` or in `INCUS_BIN_DIR` (e.g. `INCUS_BIN_DIR=$PWD/out/tools` with an
extracted client at `out/tools/incus`):

```bash
python3 scripts/test_bootstrap_e2e.py \
  --image out/images/incusos-wifi-202612221500-test.img \
  --update-v1 202612221500 --update-v2 202612221600 \
  --update-mirror out/test-update-mirror
```

Two test images are built from the same tree: V1 (the installed base image,
e.g. `202612221500-test`) and V2 (e.g. `202612221600-test`, built with
`--skip-apps` and published with `python3 scripts/publish_update.py --no-secureboot --version
<V2> --mirror out/test-update-mirror`).

The harness renders the `test-wifi` bootstrap seed with `update_test: true`,
`skip_startup_check: true`, `auto_reboot: false`, `check_frequency: 6h` and
`update_wait_url: http://10.10.0.3:8080/os/index.sjson`; the provider points at
`http://10.10.0.3:8080/os`, the address served by the `update-server` guest.
It installs V1, runs and verifies the core operator bootstrap (with a
placeholder mirror), then streams the signed test mirror into the
`update-server` guest (`/srv/update-mirror/os`, same directory the bootstrap
populates). The in-guest probe polls `index.sjson` on the update server,
triggers `POST /1.0/system/update/:check` on itself, and drives four boots:

1. **V1 — update staged from the update-server guest:** `os_version=V1`;
   `update_boot1_mirror_reachable` confirms the host fetched `index.sjson`
   from `10.10.0.3:8080`; the triggered check sets `os_status=needs_reboot`,
   `needs_reboot=true`, `os_version_next=V2` and `os_version_alternate=V2`
   (new UKI in `/boot/EFI/Linux`); the version-matched `gpu-support` extension
   for V2 is downloaded to `/var/lib/incus-os-extensions/V2/gpu-support.raw`
   while the running app stays at V1 (available versions include V2). Reboots
   with `next_boot_version: newest`.
2. **V2 — new slot:** `os_version=V2`, `os_version_alternate=V1`,
   `os_status=up_to_date`; `gpu-support` version is V2 and its sysext is
   merged (`/usr/lib/firmware/linux-firmware-gpu-version`, `/usr/lib/firmware/i915`,
   i915 kernel modules present). Then the probe simulates an unbootable new
   image by moving `/boot/EFI/Linux/IncusOS_<V2>.efi` to
   `/boot/IncusOS_<V2>.efi.rollback-test` and reboots newest (only V1 remains).
3. **V1 — backup slot (rollback):** `os_version=V1`, `os_version_next=V2`
   (no alternate UKI while V2's file is hidden); journal contains
   `Booted from backup`; `gpu-support` reverted to V1; the triggered check
   reports `os_status=update_pending` and logs `identified as problematic,
   skipping update` without re-staging V2 (still V1/V2 after 15 s); the V2 UKI
   is restored and the probe reboots newest.
4. **V2 again:** running V2, `os_version_alternate=V1`, updater reports
   `up_to_date`, `gpu-support` V2 active, then powers off.

Because IncusOS always auto-reboots when it applies an OS update during the
blocking startup check, the seed sets `skip_startup_check: true` with
`auto_reboot: false`, and the probe triggers each check explicitly with
`POST /1.0/system/update/:check` once the system is ready. With
`auto_reboot: false` the update is then staged without rebooting, which makes
the staged state observable.

Note on the API rollback path: `POST /1.0/system/:reboot` with
`{"next_boot_version":"oldest"}` was tried first. `bootctl set-oneshot`
wrote `LoaderEntryOneShot=IncusOS_<V1>.efi@main`, but systemd-boot 263 under
OVMF still selected the newest UKI on the next boot. The probe therefore
exercises the backup slot by removing the newer UKI from the ESP (the
equivalent of a failed new image / manual boot-menu selection); verify the
`next_boot_version: oldest` selection on the physical N100.

Evidence: `out/evidence/bootstrap-e2e-{summary.json,log,serial.log}` and
`out/evidence/bootstrap-update-results.txt` (all RESULT lines from the four
update boots) plus the harness workdir under `out/test-e2e/bootstrap-*/`
(serial log, ESP results, target disk).

**Reference result** on test images `202612221500-test` (V1) and
`202612221600-test` (V2): **PASS** — core bootstrap verified (all guests
running, management direct Incus API, reconciliation healthy, health checks
pass), signed mirror staged into the `update-server` guest (18 files,
2.26 GB, 15.1 s), then 4 update boots with **97 RESULT lines, 0 failures**
(`update_boot1_mirror_reachable` confirms the host fetched `index.sjson` from
`http://10.10.0.3:8080/os`), update/rollback sequence 250.0 s after staging,
total run 652.6 s.

Run (core bootstrap + update/rollback):

```bash
INCUS_BIN_DIR=$PWD/out/tools python3 scripts/test_bootstrap_e2e.py \
  --image out/images/incusos-wifi-202612221500-test.img \
  --update-v1 202612221500 --update-v2 202612221600 \
  --update-mirror out/test-update-mirror
```

* **Manual reboot/rollback paths**: the E2E test drives the update check via
  the API with `skip_startup_check: true`; the default startup auto-update +
  auto-reboot path and the maintenance window were not timed in this harness,
  and a new slot that fails to boot (kernel panic) relies on manual boot-menu
  selection — automatic boot-count rollback is not performed with UKI
  profiles.

## Follow long-running jobs yourself

```bash
# Build log
tail -f out/logs/mkosi-build-<version>.log          # or /home/hermes/.hermes/cache/scratch/mkosi-build*.log during development
# E2E run log + in-guest results
tail -f /tmp/e2e-wired.log
cat  out/test-e2e/<mode>-<stamp>/results.txt
cat  out/test-e2e/<mode>-<stamp>/summary.json
# Serial console of the VM (ANSI TUI)
strings out/test-e2e/<mode>-<stamp>/serial.log | less
# Validation
bash scripts/validate_project.sh
```

## Operator bootstrap and full simulated deployment QEMU tests

`scripts/test_bootstrap_e2e.py` exercises the real `scripts/bootstrap.sh`
against a test image. Default (core) mode:

* builds a `test-wifi` seed with `tailnet_test: true` so the test-only AP
  simulator creates a veth named `_tailscale0` and DNATs QEMU hostfwd traffic
  from `127.0.0.1:8443` into the guest API path;
* boots the image, waits for the baked Incus app and host API, and runs the
  operator bootstrap with a temporary `site.env` (`ENABLE_HERMES=false`), a
  placeholder deSEC token, the built Caddy native binary and a tiny test update
  mirror directory;
* verifies the expected guests are running, the management guest can reach the
  host Incus API directly through `homelab0` with its own certificate, the
  bootstrap completion marker exists, the reconciliation timer is active, the
  update-server serves HTTP, Caddy is active/listening on 80/443 with a working
  HTTP-to-HTTPS redirect and the deSEC module
  and can reach the test-app backend while the management guest is blocked,
  reconciliation outputs a healthy status, and `health_checks.py` passes;
* copies `out/evidence/bootstrap-e2e-{summary.json,log,serial.log}` and powers
  off QEMU.

With `--update-v1 <V1> --update-v2 <V2> --update-mirror <dir>` (core mode
only) the same run then pushes the signed test mirror into the `update-server`
guest, waits for the in-guest probe to drive the A/B update + gpu-support +
rollback sequence through four boots and power off, and asserts the update
check set (see section 4); evidence adds
`out/evidence/bootstrap-update-results.txt` and the summary gets an `update`
object. Default timeout in this mode is 5400 s.

### Full simulated deployment (`--full`)

`--full` enables Hermes and uses the real signed update mirror plus deep
checks (defaults: 12 GiB RAM — deliberately below the 16 GiB S12 Pro target
to bound builder memory, 6 vCPU, 110 GiB sparse target; guest limits total
8.25 GiB, so the target has ~7.75 GiB left for IncusOS/ZFS/cache versus
~3.75 GiB in this stricter test). QEMU drives use `cache=none` and the harness
drops copied-image page cache so the builder's 24 GiB RAM is not consumed by
page cache during the run; the Hermes role adds a 2 GiB swapfile inside the VM
and runs the installer with `HERMES_WEB_BUILD_LIGHT=1` (1 thread / 1 GiB V8
heap) so installer/build memory spikes stay bounded. **Do not run the full
QEMU test inside a 4 GiB-capped background worker scope** — QEMU's RSS grows
past 4 GiB once the full guest set is active and the scope OOM-kills it; start
it in an adequately sized transient user service instead, e.g.
`systemd-run --user --unit=atlas-full-deploy --property=MemoryMax=16G --wait
--collect --working-directory=$PWD -- bash -lc 'python3
scripts/test_bootstrap_e2e.py --full --real-acme ...'`.

* sets `ENABLE_HERMES=true` and, for the QEMU simulation only, uses the Incus
  VM agent connection for Ansible (`HERMES_ANSIBLE_CONNECTION=incus`) because
  the QEMU operator has no simulated-tailnet route to `10.10.0.40`; the test
  still verifies root SSH from `mgmt` to Hermes over `homelab0`;
* stages the signed mirror from `out/update-mirror` (override with
  `--update-mirror DIR`) instead of the placeholder, and checks the served
  `index.json`/`index.sjson` signature envelope;
* verifies Hermes VM: SSH and VNC services active, listeners on 22/5900,
  installer marker `/home/hermes/.hermes/.homelab-installed`, SSH from
  `mgmt`, full feature set installed (`hermes pm doctor` shows Chromium and
  cua-driver, `hermes computer-use status` reports the driver), computer-use
  health (`hermes computer-use doctor` with `DISPLAY=:1`), a headless
  Chromium DOM render, and a headed Chromium window on the VNC display
  (`xwininfo` sees a Chromium window);
* runs `reconcile.py --once --force-plan` on `mgmt` and requires a `healthy`
  status with all `health_checks.py` results passing (Hermes checks included
  when the VM is present).

The seed provider URL points at the internal update server
(`http://10.10.0.3:8080/os`) so the host provider matches the deployed guest.

**Reference result** on test image `202612221700-test`:
`python3 scripts/test_bootstrap_e2e.py --full --real-acme --image
out/images/incusos-wifi-202612221700-test.img` → **PASS in 2037.5 s** (34 min)
with **all 39 verification checks green** (bootstrap rc=0, real staging ACME
certificate, signed update mirror, private DNS queries incl. `hermes-ssh` /
`hermes-vnc`, all six guests Running, management reconciliation healthy, and
the full Hermes feature set: `hermes pm doctor` Chromium + cua-driver,
`hermes computer-use doctor` ok with `DISPLAY=:1`, headless and headed
Chromium, webapp status `gateway_running=true`/`auth_required=true` and login
page 200, SSH from mgmt). Evidence:
`out/evidence/bootstrap-e2e-{summary.json,log,serial.log}`.

### Real staging ACME test (`--real-acme`)

`--real-acme` uses `secrets/desec-token` instead of a placeholder and keeps
`CADDY_ACME_MODE=staging`; after bootstrap it waits for Caddy to obtain a
Let's Encrypt staging certificate via deSEC DNS-01 (90 s propagation delay),
verifies `caddy.<lab_domain>` and `test.<lab_domain>` HTTPS responses through
Caddy, and checks the presented wildcard certificate issuer contains `STAGING`.
Caddy's propagation check uses `tls_resolvers 1.1.1.1 9.9.9.9` so it does not
depend on the guest's systemd-resolved stub, which timed out on
`_acme-challenge` CNAME/TXT queries through the Incus bridge resolver in the
QEMU test.
Evidence is written to `out/evidence/bootstrap-e2e-*` (and the earlier
standalone staging check transcript is in `out/evidence/real-staging-acme.txt`).
This creates and removes `_acme-challenge.lab.<domain>` TXT records through the
real deSEC API.

### Real tailnet connection test

`scripts/test_real_tailnet_e2e.py` builds a `test-tailnet` seed
(`make_seed.py --mode test-tailnet`: test Wi-Fi AP + real `services.yaml`
Tailscale auth key) and boots the test image. The test-only probe waits for
`tailscale status --json` to reach `BackendState=Running`, logs self Tailscale
IPs/peers, verifies an online peer with `tailscale ping` (accepting a DERP-relayed
`pong from ...` reply, which is the norm behind QEMU slirp NAT), checks the
advertised `10.10.0.0/24` route, and confirms the auth key was scrubbed from
`services.yaml`. Evidence goes to `out/evidence/real-tailnet-*`. The real
tailnet interface on IncusOS is named `_tailscale0`, matching the host
firewall rule. For end-to-end DNS/TLS verification from a second tailnet
client, see `scripts/test_tailnet_client.py` below.

The operator auth key in `secrets/tailscale-authkey` is reusable, so both the
host and disposable test clients can join with it; delete the QEMU tailnet
node from the admin console when it is no longer needed.

### Real tailnet client DNS/TLS test

`scripts/test_tailnet_client.py` runs a disposable Tailscale client in an
unprivileged user/mount/network namespace with `slirp4netns` for outbound
connectivity (real TUN, no host root). It joins the tailnet with the reusable
operator auth key in `secrets/tailscale-authkey` (pass via file reference),
checks that Tailscale split DNS for `lab.<domain>` points at
`10.10.0.53`, resolves `caddy`, `test`, an unknown wildcard host and `hermes`
via that resolver, and verifies Caddy's Let's Encrypt staging certificate chain
using `test/certs/letsencrypt-staging-roots.pem` without `-k`. It also checks
HTTPS responses through Caddy to the static route, test backend and wildcard
404. The client logs out on exit.

With `--modalities` it additionally verifies every Hermes modality through the
private zone names:

* DNS: `hermes-ssh.<lab_domain>` and `hermes-vnc.<lab_domain>` resolve to the
  Hermes VM (`10.10.0.40`);
* webapp: `https://hermes.<lab_domain>/` loads the sign-in page, a
  `basic`-provider password sign-in via `/auth/password-login` succeeds (the
  password is read over SSH), `/api/auth/me` reports the `basic` session, and
  `/api/status` reports `gateway_running=true`, `auth_required=true`;
* SSH: `root@hermes-ssh.<lab_domain>` reports hostname `hermes` and
  `hermes@hermes-ssh.<lab_domain>` reports user `hermes` (operator key
  `out/bootstrap/hermes_ed25519`);
* VNC: `hermes-vnc.<lab_domain>:5900` returns an RFB 3.8 banner and offers
  VncAuth.

`scripts/prepare_tailnet_target.py --target <workdir>/target.img` patches a
powered-off target's seed: `--probe-mode api` enables the simulated
`_tailscale0` hostfwd veth, `--probe-mode real` enables the `real_tailnet_test`
probe, and `--drop-services` removes `services.yaml` (needed on an
already-bootstrapped target because IncusOS applies the services seed only
once). `scripts/test_tailnet_live.py --workdir <full-E2E workdir>` automates
the whole live flow with two boots:

1. **API-mode boot** — patches the seed to API mode, boots the installed target
   with its TPM/Secure Boot state and QEMU hostfwd on 8443, and installs a
   one-shot helper unit in the `mgmt` guest. The mgmt guest can reach the host
   IncusOS API directly on `10.10.0.1:8443`, so at the next boot it idempotently
   PUTs `/os/1.0/services/tailscale` with the reusable auth key, port 41641 and
   the advertised `10.10.0.0/24` route, then removes the key file and disables
   itself (`--skip-agent-install` skips this phase when the host Tailscale
   config is already persisted).
2. **Real-tailnet boot** — patches the seed to `real_tailnet_test` and boots
   without the simulated veth, so `tailscaled -tun=_tailscale0` owns the real
   tunnel. The test starts `test_tailnet_client.py --modalities` immediately so
   a peer is online when the probe runs `tailscale ping`, then waits for the
   new boot's probe section (the ESP is read with direct I/O because cached
   `mcopy` reads can be stale), asserts the probe checks and the client's
   required results, copies evidence and quits QEMU. Re-running the client
   script against the same booted target is cheap for iteration.

**Reference result** on the fresh target from the `full-hermes-1700` workdir
(`out/test-e2e/bootstrap-20261222-140919`): **PASS in 271.8 s**,
`agent_installed=true`; the real-tailnet probe section had **23 RESULT lines,
0 failures** (host `BackendState=Running`, self IPs, peers, `tailscale ping`
pong via DERP, `10.10.0.0/24` advertised, seed auth key scrubbed) and the
client passed **29 checks, 0 failed** — DNS for `hermes-ssh`/`hermes-vnc` →
`10.10.0.40`, Caddy staging HTTPS (`caddy` 200, `test` 200, wildcard 404),
`https://hermes.<domain>` sign-in page, basic password login, `/api/auth/me`
provider `basic`, `/api/status` `gateway_running=true`/`auth_required=true`,
SSH as root (hostname `hermes`) and `hermes` (whoami `hermes`), VNC RFB 3.8
banner + VncAuth. Evidence:
`out/evidence/real-tailnet-{live-summary.json,live-results.txt,live-serial.log,client-summary.json,client-output.txt}`.

The test requires an `incus` client on the operator `PATH` (and the Ansible
`community.general` collection) in addition to the normal bootstrap tooling.
Operator state/artifacts created by the test must be removed before a real
bootstrap (`out/bootstrap`, `tofu/terraform.tfstate*`) because they belong to
the disposable QEMU host.
