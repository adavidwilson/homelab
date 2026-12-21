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
  `lo`, `tailscale0`, and the management guest exception on `homelab0`
  (`10.10.0.2`); DHCP replies are accepted; wireless per-interface rules accept
  UDP 41641 and drop LAN traffic.
* **Baked primary application**: the signed `incus.raw` sysext is baked into
  the seed-data partition behind the seed tar area; `incus-osd` installs and
  verifies it before the startup update check, so first boot does not require
  an update server. No bootstrap service, repository snapshot, or secret is
  baked into the image.
* **Build tooling (rootless)**: clean-checkout reproducible `scripts/build.sh`,
  rootless helper `.deb` builder, pure-Python GPT raw/ISO conversion, seed
  injection, baked-app injection (`scripts/inject_baked_incus.py`), site image
  builder, Caddy image builder and signed update publisher. Personal signing
  keys live in gitignored `keys/incusos/`.
* **Service platform**: `config/homelab.yaml` is the source of truth;
  `scripts/render_config.py` derives OpenTofu variables, Ansible inventory,
  firewall rules and Caddy routes. `tofu/` manages the `homelab0` network and
  service guests (all unprivileged LXC containers except the Hermes VM).
  `ansible/` has roles for management, update-server, Caddy, example backend
  and Hermes, plus bootstrap and finalize playbooks.
* **Operator bootstrap**: `scripts/bootstrap.sh` prepares an isolated Incus
  client config and repository snapshot, then drives the shared OpenTofu root
  and Ansible playbooks: creates `homelab0` and `mgmt`, initializes the
  management guest with its own per-install Incus certificate, deploys the
  service guests, stages the Caddy image and update mirror, and hands OpenTofu
  state to the management guest's reconciliation timer.
* **Testing**: host unit tests, `scripts/validate_project.sh`, QEMU E2E
  `scripts/test_e2e.py` with a test-only in-guest probe/AP simulator, and
  `scripts/test_bootstrap_e2e.py` for the full operator bootstrap.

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
* **Operator bootstrap E2E** (`scripts/test_bootstrap_e2e.py`): PASS — fresh
  test image, simulated tailnet ingress, real `scripts/bootstrap.sh`: `mgmt`,
  `update-server`, `caddy`, `test-app` all Running; management guest reached
  host Incus API directly through `homelab0` with its own certificate;
  reconciliation timer active; update-server HTTP reachable; evidence in
  `out/evidence/bootstrap-e2e-*`.

## What remains untested / needs manual work

* **Physical N100 hardware**: actual Wi-Fi chipset/firmware, firmware Secure
  Boot Setup Mode/custom key enrollment, physical TPM 2.0/Intel PTT sealing,
  USB boot, performance/power. QEMU with mac80211_hwsim is a simulation.
* **WPA3-SAE E2E**: supported in code and test AP (`TEST_AP_SAE=1`), not
  executed in this iteration; verify on the N100.
* **Real tailnet and deSEC**: the QEMU bootstrap test uses a placeholder deSEC
  token and simulated tailnet; real Tailscale join/route approval and ACME
  staging issue still need a real host run.
* **Hermes VM deployment**: disabled in the bootstrap QEMU test
  (`ENABLE_HERMES=false` due to RAM limits); role exists but full VM
  provisioning needs a real host run.
* **Full OS A/B update/rollback**: publisher supports full OS artifacts, but
  only app installation and manifest verification were exercised.
* **Real site image**: depends on real Wi-Fi/Tailscale/deSEC credentials and
  `site.env`; existing local outputs are test artifacts.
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

1. Provide real credentials (`secrets/wifi-ssid`, `secrets/wifi-password`,
   `secrets/tailscale-authkey`, `secrets/desec-token`), `site.env`, and the
   signed update mirror.
2. Build production and Caddy images, publish the update mirror, and build the
   site image with `scripts/make_site.py --mode real ...`.
3. Firmware: UEFI boot, TPM 2.0/PTT, Secure Boot Setup Mode/custom keys (or
   degraded seed), USB boot selection.
4. Boot USB, wait for install, retrieve the LUKS recovery key, approve the
   Tailscale route, and run `make bootstrap HOST=<tailnet-ip>` from a tailnet
   operator machine.
5. Verify the hardware checklist in `docs/hardware.md`; back up `keys/incusos/`
   offline and rotate the single-use Tailscale key.

## Suitability for deployment on the target N100

**Conditional.** The software path builds reproducibly rootless and passes
QEMU E2E tests for Secure Boot/TPM/LUKS, unattended install, WPA2 Wi-Fi,
firewall isolation, signed custom update channel, guest NAT and the full
operator bootstrap. Validate the physical N100 Wi-Fi/firmware/TPM/USB path and
run with real credentials before relying on it for the personal appliance.
