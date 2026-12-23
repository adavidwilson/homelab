# Final report — Custom Wi-Fi-enabled IncusOS appliance

## What was implemented

* **Patched IncusOS** pinned at upstream `lxc/incus-os`
  `464517a425e5e06992f4aa8e7ba1a450e34d06ef`, maintained as four patches
  (`patches/0001-wireless-iwd-network-and-seed-support.patch`,
  `patches/0002-build-adjustments-for-rootless-wifi-appliance.patch`,
  `patches/0003-baked-incus-app.patch`,
  `patches/0004-skip-existing-preseed-certificates.patch`) applied by
  `scripts/build.sh` to a clean upstream checkout.
* **Wi-Fi as a first-class interface**: `wireless` object (ssid/passphrase/
  hidden), wireless state reporting, `hwaddr: auto`, 90 s association timeout,
  non-fatal boot when the AP is absent, validation rules, and no bridge/veth/
  MAC-rename for wireless interfaces. iwd owns L2 association only;
  systemd-networkd remains the single owner of IPv4 configuration, routes, DNS
  and NTP.
* **Credential scrubbing**: after successful apply, `wifi.yaml` is deleted
  from the installed seed partition and passphrases are stripped from
  `network.*`; the Tailscale `auth_key` is stripped from `services.*` only
  after the services seed is applied and persisted.
* **Firewall**: nftables input chain drops TCP 8443 on every interface except
  `lo`, `_tailscale0`, and the management guest exception on `homelab0`
  (`10.10.0.2`); DHCP replies are accepted; wireless per-interface rules accept
  UDP 41641 and drop LAN traffic.
* **Baked applications**: the signed `incus.raw` and `gpu-support.raw` sysexts
  are baked into the seed-data partition behind the seed tar area; `incus-osd`
  installs and verifies both before the startup update check, so first boot
  does not require an update server. The `gpu-support` sysext carries
  `linux-firmware-gpu` (i915/xe/amdgpu/nvidia/intel-vpu firmware) plus the
  base image's GPU kernel modules (i915, xe, amdgpu, nouveau, ivpu). The
  proprietary NVIDIA userland and `nvidia-open-gpu-kernel-modules` are skipped
  at build time (`INCUSOS_SKIP_APPS`), as is the NVIDIA kernel-module build.
  No bootstrap service, repository snapshot, or secret is baked into the
  image.
* **Build tooling (rootless)**: clean-checkout reproducible `scripts/build.sh`,
  rootless helper `.deb` builder, pure-Python GPT raw/ISO conversion, seed
  injection, baked-app injection (`scripts/inject_baked_incus.py`), site image
  builder, Caddy image builder and signed update publisher. Personal signing
  keys live in gitignored `keys/incusos/`.
* **Service platform**: `config/homelab.yaml` is the source of truth;
  `scripts/render_config.py` derives OpenTofu variables, Ansible inventory,
  firewall rules and Caddy routes. `tofu/` manages the `homelab0` network and
  service guests (all unprivileged LXC containers except the Hermes VM).
  `ansible/` has roles for management, update-server, Caddy, private tailnet
  DNS (`dns`), example backend and Hermes, plus bootstrap and finalize
  playbooks. The `dns` guest (`10.10.0.53`) is an authoritative dnsmasq for
  `lab.<domain>`; no service A/CNAME records are published in deSEC. Caddy uses
  `tls_resolvers 1.1.1.1 9.9.9.9` for DNS-01 propagation checks.
* **Operator bootstrap**: `scripts/bootstrap.sh` prepares an isolated Incus
  client config and repository snapshot, then drives the shared OpenTofu root
  and Ansible playbooks: creates `homelab0` and `mgmt`, initializes the
  management guest with its own per-install Incus certificate, deploys the
  service guests, stages the Caddy image and update mirror, and hands OpenTofu
  state to the management guest's reconciliation timer.
* **Testing**: host unit tests, `scripts/validate_project.sh`, QEMU E2E
  `scripts/test_e2e.py` with a test-only in-guest probe/AP simulator,
  `scripts/test_bootstrap_e2e.py` for the operator bootstrap, and its
  `--update-v1/--update-v2` mode for A/B OS updates, the version-matched
  `gpu-support` update, and rollback to the backup slot — served by the
  appliance's own `update-server` guest (no helper server on the builder).
* **Publisher**: `scripts/publish_update.py` includes the `gpu-support`
  manifest/artifact alongside `incus`/`debug` and the full OS update set.

## What was successfully tested

* `scripts/validate_project.sh`: **27/27 checks passed** (sequential patch
  application, Go build/unit tests, gofmt, patch-content assertions, seed
  hygiene, raw/ISO GPT verification, public seed tar area empty with baked
  Incus app header present, wireless package manifest checks, no hostapd in the
  production manifest, and UKI signature verification). Lint checks:
  shellcheck, shfmt, ruff, yamllint, ansible-lint, OpenTofu formatting/
  validation and markdownlint pass with the repository configuration.
* **Production image**: `incusos-wifi-202612211800.{img,iso}` built from a clean
  upstream checkout with all three patches.
* **QEMU E2E Wi-Fi**: test image `202612212000-test`, seed `test-wifi`:
  **PASS — 43/43 checks, 2 boots, 0 failures without an update server**.
* **QEMU E2E wired**: test image `202612211739-test`: PASS — 19/19 checks.
* **Full operator bootstrap with Hermes VM, signed mirror and real LE staging
  ACME** (`full-deploy8`, test image `202612212100-test`): PASS in 1815.7 s —
  six guests Running (`mgmt`, `update-server`, `caddy`, `dns`, `test-app`,
  `hermes`), private DNS queries, Caddy staging cert, Caddy→test-app proxy,
  mgmt→test-app blocked, reconciliation `healthy` with all 22 health checks,
  signed update index/S-MIME, Hermes SSH + VNC active, Hermes installer marker
  present, mgmt→Hermes SSH working.
* **Rebuilt-image bootstrap E2E** (`atlas-core9`, test image
  `202612220030-test`): PASS (RC=0) after the `_tailscale0` host-firewall and
  tailnet-SNAT guest-firewall changes; five service guests Running, host API
  reached through the simulated `_tailscale0` veth, DNS/Caddy/health/reconcile
  checks green. The rebuilt image was not re-run through the full Hermes path.
* **Real tailnet join + split DNS + HTTPS** (real Tailscale auth key,
  `full-deploy8` target): host `atlas` joined the tailnet, advertised
  `10.10.0.0/24`, and a second real tailnet client (in an unprivileged
  namespace) confirmed `SplitDNSRoutes.lab.example.com → 10.10.0.53`,
  resolved `caddy`/`test`/`wildcard-probe`/`hermes` to `10.10.0.10`, and
  verified Caddy's Let's Encrypt staging cert without `-k` (`caddy` 200,
  `test` 200, wildcard 404, `hermes` 502; `CN=*.lab.example.com`,
  issuer `(STAGING) Baloney Bulgur YE2`, `openssl_verify_rc=0`). Live
  firewall hotfixes for Tailscale SNAT `10.10.0.1` were required; those rules
  are now in `render_config.py`. Evidence in
  `out/evidence/real-tailnet-client-live.txt`.
  The real host firewall bug found by this test was the IncusOS tun name
  `_tailscale0`; fixed in patch 0001 and verified in `atlas-core9`. A second
  boot of the target rejoined `atlas` from persisted Tailscale state without
  consuming an auth key; the ephemeral second-client node was later removed
  when its namespace processes were cleaned up by a session reset.

## Rebuild and follow-up verification (2026-12-22)

After the private-DNS/tailnet commit, the artifacts were rebuilt and three
gaps were closed:

* `scripts/validate_project.sh`: **29/29 passed** on production image
  `202612221200` (adds baked `gpu-support.raw` header/offset bounds checks,
  baked-application list assertion, and `INCUSOS_SKIP_APPS` assertion).
  Production image `202612221200` built in 268 s (base, incus, debug,
  gpu-support) with both sysexts baked; signed mirror published to
  `out/update-mirror` (2.2 GiB) and the real site image built with the
  two-USB flow (`out/deploy/atlas.{iso,img}` + `atlas-seed.img` +
  `atlas.seed.tar`) using the real Wi-Fi/Tailscale secrets (`site.env` keeps
  `CADDY_ACME_MODE=staging` as requested).
* **Bootstrap + A/B update + gpu-support + rollback E2E**
  (`scripts/test_bootstrap_e2e.py --update-v1 202612221500 --update-v2
  202612221600 --update-mirror out/test-update-mirror`, test images
  `202612221500-test` (V1) and `202612221600-test` (V2)): **PASS** — core
  operator bootstrap verified (guests running, mgmt direct Incus API,
  update-server HTTP, Caddy/deSEC, reconciliation healthy, health checks), then
  the signed test mirror was staged into the appliance's **own `update-server`
  guest** (18 files, 2.26 GB, 15.1 s). The host fetched
  `http://10.10.0.3:8080/os/index.sjson` (`update_boot1_mirror_reachable`) and
  the in-guest probe drove 4 boots, **97 RESULT lines, 0 failures**
  (update/rollback sequence 250.0 s after staging; total run 652.6 s):
  1. V1 triggered an API update check against its own update-server guest
     (`auto_reboot: false`, `skip_startup_check: true`): `os_status=needs_reboot`,
     `needs_reboot=true`, `os_version_next=V2`, alternate UKI V2 present;
     `incus` and `gpu-support` V2 were downloaded from the guest mirror
     (`available_versions` includes V2) while the running gpu-support stays V1.
  2. V2 booted: `os_version=V2`, alternate V1, `up_to_date`; gpu-support V2
     active (firmware + i915 kernel modules merged into `/usr`).
  3. Rollback: with the V2 UKI removed from `/boot/EFI/Linux`, V1 booted from
     the backup slot (`Booted from backup`), gpu-support reverted to V1, the
     triggered check reported `update_pending`, logged `identified as
     problematic, skipping update`, and did not re-stage V2.
  4. Returning to newest booted V2 again (`up_to_date`, gpu-support V2) and
     powered off.
* **Builder-side helper server removed**: the former `scripts/test_update_e2e.py`
  (temporary Python HTTP mirror on `127.0.0.1:8123`) and the `test-update` seed
  mode are gone; the update/rollback test now runs on top of the bootstrap E2E
  with the mirror served by the update-server guest.
* **QEMU E2E on the rebuilt test image `202612221600-test`**: wired
  **PASS 19/19** (2 boots, 173.6 s) and Wi-Fi **PASS 43/43** (2 boots,
  284.6 s) with both `incus.raw` and `gpu-support.raw` baked in.
* **Notes found while testing**: IncusOS always auto-reboots when the
  blocking startup update check applies an OS update (so the probe triggers
  the check via `POST /1.0/system/update/:check` instead);
  `POST /1.0/system/:reboot {"next_boot_version":"oldest"}` wrote
  `LoaderEntryOneShot=IncusOS_<V1>.efi@main` via `bootctl set-oneshot`, but
  systemd-boot 263 under OVMF still booted the newest UKI — the probe therefore
  triggers the backup slot by removing the newer UKI; verify the API/boot-menu
  selection on real hardware.
* **Doc fixes**: stale `PermanentMACAddress` troubleshooting text changed to
  `MACAddress`; README status refreshed; docs updated for gpu-support, the
  publisher, the update/rollback test and the corrected rollback description
  (rollback is manual: boot menu or API slot selection; there is no automatic
  boot-count rollback with UKI profiles).

## Full Hermes deployment and tailnet modalities (2026-12-22)

* **Full Hermes feature set** (VM retained; installer runs without
  `--skip-browser`/`--skip-computer-use`): the Hermes role installs the
  desktop/X11 and Chromium/cua-driver runtime packages, runs VNC through
  `/usr/local/bin/hermes-vnc-session` on the user's systemd D-Bus (one AT-SPI
  bus for desktop apps and the gateway), exports `DISPLAY=:1`/`XAUTHORITY` in
  `hermes-gateway.service`, exports `DISPLAY=:1` in `~/.bashrc`, enables the
  webapp (`hermes webapp --build-only`, `public_url`, Caddy trusted proxy,
  basic-auth password in `/home/hermes/.hermes/webapp-password.txt`) and adds
  private DNS records `hermes-ssh`/`hermes-vnc.<lab_domain>` → `10.10.0.40`.
* **Full operator bootstrap + real LE staging ACME**:
  `scripts/test_bootstrap_e2e.py --full --real-acme` on fresh test image
  `202612221700-test` → **PASS in 2037.5 s** with **all 39 verification checks
  green** (six guests Running, real staging wildcard certificate, signed
  update mirror, private DNS incl. the new `hermes-ssh`/`hermes-vnc` records,
  management reconciliation healthy, and Hermes full-feature checks:
  `hermes pm doctor` Chromium 1254 + cua-driver 0.76.3,
  `hermes computer-use doctor` ok with `DISPLAY=:1`, headless and headed
  Chromium on the VNC display, webapp `/api/status` `gateway_running=true` /
  `auth_required=true`, login page 200, SSH from mgmt). Evidence:
  `out/evidence/bootstrap-e2e-{summary.json,log,serial.log}`.
* **Real-tailnet modality verification**: `scripts/test_tailnet_live.py` on the
  fresh target workdir `out/test-e2e/bootstrap-20261222-140919` → **PASS in
  271.8 s**. IncusOS applies `services.yaml` only once
  (`ServicesSeedApplied=true` on an already-bootstrapped target), so the test
  boots an API-mode phase to install a one-shot helper in the `mgmt` guest
  (which reaches the host IncusOS API on `10.10.0.1:8443`); on the real-tailnet
  boot the helper PUTs `/os/1.0/services/tailscale` with the reusable operator
  auth key and self-disables. Probe: **23 RESULT lines, 0 failures** (host
  `BackendState=Running`, self IP, peers, `tailscale ping` pong via DERP,
  `10.10.0.0/24` advertised, seed scrubbed). Client: **29 checks, 0 failed** —
  `hermes-ssh.lab.example.com` resolves to `10.10.0.40`, root and `hermes`
  SSH login succeed, `hermes-vnc.lab.example.com:5900` returns RFB 3.8
  + VncAuth, `https://hermes.lab.example.com` serves the sign-in page,
  basic password login succeeds, `/api/auth/me` reports provider `basic` and
  `/api/status` reports `gateway_running=true`/`auth_required=true`; Caddy
  staging cert verified without `-k` (`caddy` 200, `test` 200, wildcard 404).
  Evidence: `out/evidence/real-tailnet-{live-summary.json,live-results.txt,live-serial.log,client-summary.json,client-output.txt}`.
* **Test-harness fixes found during the live runs**: ESP results are read with
  direct I/O for live polling (`mcopy` via host page cache can return stale
  data); the probe's `tailscale ping` check now accepts a DERP-relayed
  `pong from ...` reply (exit code was previously non-zero for DERP-only pongs
  behind QEMU slirp NAT) with `--until-direct=false`; the client SSH uses
  `-F` an empty config inside the user namespace to avoid a strict-ownership
  error on `/etc/ssh/ssh_config.d`; test clients now reuse the reusable
  `secrets/tailscale-authkey` (the separate client key is gone).

## Physical N100 deployment (2026-12-22)

The appliance was installed and bootstrapped on a physical N100 mini-PC.

* **Boot/install**: UEFI boot from the single-USB site image (`202612221200`
  base with the real Wi-Fi/Tailscale/deSEC seed) wiped and encrypted the NVMe
  target; custom Secure Boot keys were enrolled (`/os/1.0/system/security`
  reports `TestOS` PK/KEK/db certificates) and `root`/`swap` unlocked via TPM
  (`unlocked (TPM)`). Wi-Fi associated on `wlan0` with DHCP; Tailscale joined
  as `atlas` and advertised `10.10.0.0/24` (route approved).
* **Operator bootstrap**: `scripts/bootstrap.sh --host <tailnet-ip>` from an
  operator machine on the tailnet completed in **2133 s** with all play recaps
  `failed=0`: six guests Running (`mgmt`, `update-server`, `caddy`, `dns`,
  `test-app`, `hermes`). Stale QEMU OpenTofu state was moved aside first
  (`out/backup-prehardware/`). Because the builder did not accept the
  `10.10.0.0/24` tailnet route, this run rendered a one-off `site.env` with
  `HERMES_ANSIBLE_CONNECTION=incus` so Ansible drove the Hermes VM through the
  Incus agent; afterwards `mgmt` was restored to the production `site.env`
  (SSH inventory) and `reconcile.py --once --force-plan` reported `healthy`.
* **Production ACME**: Caddy provisioned a real Let's Encrypt wildcard
  certificate for `*.lab.example.com` via deSEC DNS-01 (issuer
  `Let's Encrypt YE2`, valid 2026-12-22 → 2027-03-22). Verified with system
  trust: `caddy` 200, `test` 200, `hermes` 302, wildcard host 404.
* **Management and health**: `mgmt` reconciliation status `healthy` with all
  **23/23** health checks passing (host API, six guests, DNS records incl.
  `hermes-ssh`/`hermes-vnc`, Caddy TLS listener, test-app via Caddy,
  update-server HTTP, Hermes SSH/VNC/listeners/agent marker). `update-server`
  serves the signed mirror (4.3 GiB staged, ~3.8 GiB free on its 8 GiB disk).
* **Tailnet modalities on hardware**: a disposable tailnet client
  (route-accepting user/net namespace) verified split DNS, private names
  (`caddy`/`test`/`hermes` → `10.10.0.10`, `hermes-ssh`/`hermes-vnc` →
  `10.10.0.40`), HTTPS with the production cert verified against the system
  trust store, Hermes webapp sign-in page + basic password login +
  `/api/auth/me` (`basic`) + `/api/status` (`gateway_running=true`,
  `auth_required=true`), SSH as `root` and `hermes`, and VNC RFB 3.8 + VncAuth.
  The test script's `tls_cert_staging` line echoes FAIL only because it still
  asserts the staging issuer string for setup-time tests; the production
  certificate verified successfully with `curl --cacert` system roots.
* **Hardware-side findings**: the TUI `Network configuration` footer was blank
  for Wi-Fi on `202612221200` (logical `wifi` name vs kernel `wlan0`), fixed
  in `202612222120`. On 2026-12-22 the N100 was live-upgraded from
  `202612221200` to `202612222120` by triggering an OS-only update check from
  the `mgmt` guest through the host IncusOS API (`POST
  /os/1.0/system/update/:check` with `{"os_only": true}`); with `auto_reboot:
  true` the host applied the update and rebooted in ~4 min (API down
  18:13:56–18:17:11 EST). All six guests came back Running, `mgmt`
  reconciliation reported healthy 23/23, and production HTTPS redirect / SSH /
  VNC were re-verified. The startup/full update check initially reported
  `Failed to check for Secure Boot key updates`; journal logs showed the
  startup check races the update-server guest (5 s dial timeout to
  `10.10.0.3:8080` before the Incus application starts). Production
  `update.yaml` now sets `skip_startup_check: true` (and the host config was
  updated), so scheduled maintenance-window and manual API checks run once the
  server is reachable. `scripts/publish_update.py` now builds the gzip-compressed
  `SecureBootKeys_<version>.tar.gz` from `keys/incusos/certs/efi/updates/*.auth`
  and publishes an `update-secureboot` index entry. Full update checks from the
  `mgmt` guest then applied and confirmed both pending Secure Boot key updates
  on the N100 — `TestOS - Secure Boot 3 R1` (`db`, fingerprint `FA48633B…`) and
  `TestOS - Secure Boot 4 R1` (`dbx`, fingerprint `250A5E12…`) — each followed
  by a reboot and `Secure Boot update confirmed` in the journal; a subsequent
  full check completed with `needs_reboot=false` and all six guests / 23-of-23
  health checks passed. Recovery keys were rotated on 2026-12-22 after
  accidental exposure in tool output (new LUKS and ZFS `local` keys stored
  under `keys/recovery/`; operator backup archive under `out/backups/`) and
  `encryption_recovery_keys_retrieved` was set to `true`. The reusable
  Tailscale auth key was revoked. Later that day the host was live-upgraded to
  `202612230030` via a full mgmt-triggered update check (reboot ~38 s);
  `patches/0004` makes the seed preseed idempotent, so the version-change boot
  logged `Skipping already trusted preseed certificate`, reported
  `/os/1.0/applications/incus` `initialized=true`, and had no `Failed to create
  certificate "admin"` error or fallback HTTPS listener warning; a second
  reboot confirmed clean logs and 23/23 health checks. Tailscale split DNS for
  `lab.example.com` → `10.10.0.53` was already configured.

## What remains untested / needs manual work

* **Hardware validation follow-ups on the N100**: WPA3-SAE association (bring-up
  used a WPA2-class AP); exact Wi-Fi chipset/firmware load (`lspci -nnk`/`dmesg`
  not recorded); LAN-side `:8443` isolation from a separate LAN host; the
  recovery-key restore path (retrieval/storage is complete and marked
  retrieved); Quick Sync/i915 transcode;
  long-run stability/power.
* **Update policy on hardware / full OS A/B with auto_reboot**: the manual
  mgmt-triggered OS-only update check with `auto_reboot: true` (`202612221200`
  → `202612222120`) and full update checks including Secure Boot key updates
  (DB-3 `db` and DBX-4 `dbx` applied and confirmed across two reboots) were
  exercised on the physical N100 (all six guests and 23/23 health checks
  verified afterwards). `skip_startup_check: true` prevents the pre-Incus
  startup check timeout; the update-server guest serves full checks once up.
  Still untested: the scheduled maintenance-window check path, the firmware-dropped
  Secure Boot update manual-enrollment fallback, a full OS A/B rollback
  triggered by an unbootable new slot (panic), and `next_boot_version: oldest`
  on the N100 firmware. Visual confirmation of the TUI Wi-Fi footer fix on the
  N100 console remains.
* **Manual boot-menu rollback path** on hardware.
* **Guest backups**: host A/B rollback does not cover guest disks; independent
  backup jobs are future work.

## Known limitations

* Custom personal key chain (`TestOS` CNs) means upstream update channels
  cannot be trusted; use the custom signed update mirror.
* Single-USB site image carries plaintext Wi-Fi PSK/Tailscale auth key in its
  seed partition until first-boot scrub; use the separate `SEED_DATA` USB flow.
* IPv6 on the wireless uplink is not configured; `homelab0` uses IPv4 only.
* Caddy is an unprivileged LXC container running the pinned xcaddy-built native
  binary as a systemd service; Hermes is the only VM.

## Required manual steps

1. Real credentials are in place (`secrets/wifi-ssid`, `secrets/wifi-password`,
   `secrets/tailscale-authkey`; `secrets/desec-token`). `site.env` is set to
   `CADDY_ACME_MODE=production` (it is gitignored — keep it with the repo on
   the tailnet operator machine used for `make bootstrap`).
2. Artifacts are built for image `202612230030`: production image, signed
   update mirror (`out/update-mirror`, carrying `202612222120` and
   `202612230030`). The single-USB site image (`out/deploy/atlas.{iso,img}`
   with embedded seed + `atlas.seed.tar` + `atlas.sha256`) is still built from
   `202612222120`; rebuild it from `202612230030` after supplying a fresh
   Tailscale auth key (the embedded key was revoked). Overwrite/destroy the USB
   and treat the image as secret after install.
3. **Done on the physical N100 (2026-12-22)**: firmware UEFI/TPM/Secure Boot
   Setup Mode, USB boot/install, Tailscale join + subnet route approval,
   production ACME certificate, operator bootstrap and tailnet modality
   verification (see "Physical N100 deployment" above).
4. **Still outstanding on the physical N100**: destroy the single-USB install
   media; exercise the scheduled maintenance-window update path and the
   rollback path; visually confirm the TUI Wi-Fi footer on the console (OS is
   now `202612230030`); complete `docs/hardware.md` hardware checklist items
   still open. Recovery keys were rotated, archived and marked retrieved; the
   reusable Tailscale auth key was revoked; a fresh auth key is needed before
   rebuilding the site image.

## Suitability for deployment on the target N100

**Validated on hardware; remaining caveats.** The software path builds
reproducibly rootless and passes QEMU E2E tests plus a full physical N100
bring-up on 2026-12-22 (single-USB install, custom Secure Boot keys, TPM LUKS,
real Wi-Fi association, Tailscale, operator bootstrap, production Let's
Encrypt ACME, healthy reconciliation and tailnet webapp/SSH/VNC checks). Before
treating it as a fully production-hardened appliance, finish the remaining
items above: store the encryption recovery key, revoke the seed's Tailscale
auth key and destroy the USB, exercise scheduled update/rollback,
add guest backups, and test WPA3 if used.
