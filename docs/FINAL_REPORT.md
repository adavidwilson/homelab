# Final report — Custom Wi-Fi-enabled IncusOS appliance

## What was implemented

* **Patched IncusOS** pinned at upstream `lxc/incus-os`
  `464517a425e5e06992f4aa8e7ba1a450e34d06ef`, maintained as three patches
  (`patches/0001-wireless-iwd-network-and-seed-support.patch`,
  `patches/0002-build-adjustments-for-rootless-wifi-appliance.patch`,
  `patches/0003-baked-incus-app.patch`) applied by `scripts/build.sh` to a
  clean upstream checkout.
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

## What remains untested / needs manual work

* **Physical N100 hardware**: actual Wi-Fi chipset/firmware, firmware Secure
  Boot Setup Mode/custom key enrollment, physical TPM 2.0/Intel PTT sealing,
  USB boot, performance/power, and Quick Sync/i915 with real hardware. QEMU
  with mac80211_hwsim is a simulation.
* **WPA3-SAE E2E**: supported in code and test AP (`TEST_AP_SAE=1`), not
  executed; verify on the N100.
* **Real site image on hardware**: single-USB image built from `202612222120`
  (`out/deploy/atlas.{iso,img}` with embedded real Wi-Fi/Tailscale seed;
  `site.env` now `CADDY_ACME_MODE=production`; includes the TUI Wi-Fi IP footer
  fix); not booted on the N100 and the first **production** Let's Encrypt
  issuance during bootstrap is not yet exercised (staging flow verified
  end-to-end). The TUI fix itself is Go-build/test verified only, not yet
  observed on the N100. Treat the single-USB image/USB as secret-bearing.
* **Update policy on hardware / full OS A/B with auto_reboot**: the E2E test
  staged and activated an OS update explicitly; the maintenance-window +
  auto_reboot path and a full OS A/B rollback triggered by an unbootable new
  slot (panic) were not exercised. `next_boot_version: oldest` selection
  needs verification on the N100 firmware.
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
2. Artifacts are built for image `202612222120`: production image, signed
   update mirror (`out/update-mirror`, carrying `202612221200` and
   `202612222120`) and the single-USB site image
   (`out/deploy/atlas.{iso,img}` with embedded seed + `atlas.seed.tar` +
   `atlas.sha256`; overwrite/destroy the USB and treat the image as secret
   after install).
3. Firmware: UEFI boot, TPM 2.0/PTT, Secure Boot Setup Mode/custom keys (or
   degraded seed), USB boot selection.
4. Boot USB, wait for install, retrieve the LUKS recovery key, approve the
   Tailscale route, and run `make bootstrap HOST=<tailnet-ip>` from a tailnet
   operator machine.
5. Verify the hardware checklist in `docs/hardware.md`; back up `keys/incusos/`
   offline and rotate the reusable Tailscale auth key.

## Suitability for deployment on the target N100

**Conditional.** The software path builds reproducibly rootless and passes
QEMU E2E tests for Secure Boot/TPM/LUKS, unattended install, WPA2 Wi-Fi,
firewall isolation, signed custom update channel, guest NAT and the full
operator bootstrap. Validate the physical N100 Wi-Fi/firmware/TPM/USB path and
run with real credentials before relying on it for the personal appliance.
