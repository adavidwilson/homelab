# Historical development record

This document preserves dated milestones and verification evidence from the
development of the Wi-Fi-enabled IncusOS appliance. It is **historical**; for
current architecture, operations, testing and security guarantees use the
other documents in `docs/`. Where this record and current code differ, current
code wins.

## Milestones

- **Wi-Fi IncusOS patch set.** Upstream `lxc/incus-os` at
  `464517a425e5e06992f4aa8e7ba1a450e34d06ef` was patched in four increments:
  `0001` wireless/iwd/networkd/seed support and host API firewall restriction;
  `0002` rootless build adjustments (no NVIDIA kernel modules, image/app
  filters, mtools Secure Boot injection); `0003` baked signed `incus` and
  `gpu-support` applications in seed-data plus a 2 GiB seed-data partition;
  `0004` idempotent seed preseed certificate handling on app version changes.
- **Rootless build pipeline.** `scripts/build.sh` replaced the upstream
  rootful Makefile path with a clean-checkout mkosi build, pure-Python GPT
  raw→ISO conversion, helper `.deb` builder, mtools seed/Secure Boot
  injection, baked-app injection and personal signing keys in `keys/incusos/`.
- **Operator/service layer.** `config/homelab.yaml` became the service catalog
  rendered by `scripts/render_config.py` into OpenTofu variables, Ansible
  inventory, per-guest nftables rules, Caddy routes and private DNS records.
  `scripts/bootstrap.sh` deploys `homelab0`, `mgmt` and the service guests;
  `mgmt` runs the Git reconciliation timer, health checks, snapshot/rollback
  helpers and GitHub sync. The stack grew from five service guests to seven
  with the `dns` guest (private tailnet split DNS) and the `monitoring` guest
  (Prometheus/Grafana/Loki).
- **Hermes deployment.** The `hermes` VM got the full Hermes Agent feature set
  (desktop/VNC, Chromium/cua-driver, computer-use checks), webapp behind Caddy
  with basic sign-in, private `hermes-ssh`/`hermes-vnc` DNS records and
  tailnet-only SSH/VNC.
- **Developer tooling.** The Makefile was removed and replaced by the pinned
  mise task API (`./bin/mise run <task>`), shared Debian 13 toolchain in
  `env/toolchain/`, light dev container, ephemeral builder VM lifecycle,
  capability doctor, secrets check and generated `docs/tasks.md`.
- **Monitoring stack.** A separate `monitoring` LXC guest runs Prometheus
  3.17.0, Grafana 13.4.1 and Loki 3.7.11 with the official Incus dashboard
  (ID 19727 revision 15), a metrics client certificate generated in the guest,
  Incus native `logging.loki01.*` forwarding and Grafana exposed only through
  Caddy.

## Recorded test evidence (historical)

These results were observed at the stated dates on the stated images. They are
not current guarantees for later builds; see `docs/testing.md` for the test
suite and the latest recorded results summary.

- **2026-12-22 — host-side validation.** `scripts/validate_project.sh`
  passed 27/27 earlier in the day, then **29/29** on production image
  `202612221200` after adding baked `gpu-support.raw` checks. (Current test
  suite and counts are recorded in `docs/testing.md`.)
- **2026-12-22 — QEMU install/Wi-Fi E2E.** On test image `202612221600-test`:
  wired **19/19** (2 boots, 173.6 s) and Wi-Fi **43/43** (2 boots, 284.6 s),
  both with `incus.raw` + `gpu-support.raw` baked in.
- **2026-12-22 — bootstrap + A/B update + gpu-support + rollback E2E.**
  Test images `202612221500-test` (V1) and `202612221600-test` (V2):
  **PASS** — core operator bootstrap verified, signed test mirror staged into
  the appliance's own `update-server` guest (18 files, 2.26 GB, 15.1 s), four
  update boots with **97 RESULT lines, 0 failures**; update/rollback sequence
  250.0 s after staging, total run 652.6 s.
- **2026-12-22 — full Hermes deployment + real LE staging ACME.**
  `scripts/test_bootstrap_e2e.py --full --real-acme` on test image
  `202612221700-test`: **PASS in 2037.5 s**, all 39 verification checks green
  (six guests at the time, staging wildcard cert, signed mirror, private DNS,
  Hermes full feature set, webapp, SSH from mgmt).
- **2026-12-22 — real tailnet join and client modalities.** Test target from
  the full-deploy workdir: **PASS in 271.8 s**; probe section 23 RESULT lines,
  0 failures; disposable client 29 checks, 0 failed (Tailscale split DNS,
  Caddy staging cert, `hermes-ssh`/`hermes-vnc` resolution, webapp sign-in,
  SSH as root/hermes, VNC RFB/VncAuth).
- **2026-12-22 — physical N100 bring-up.** Single-USB install from image
  `202612221200` with real Wi-Fi/Tailscale/deSEC seed: UEFI/USB boot, custom
  Secure Boot keys enrolled, TPM-sealed root/swap, WPA2-class Wi-Fi association
  with DHCP, Tailscale join advertising `10.10.0.0/24`, operator bootstrap
  (six guests at the time, all play recaps failed=0), production Let's Encrypt
  wildcard certificate via deSEC DNS-01, healthy management reconciliation
  (23/23 health checks at the time), tailnet client DNS/webapp/SSH/VNC checks.
  A management-triggered OS-only update check upgraded the host
  `202612221200` → `202612222120` with auto-reboot (~4 min) and later full
  checks applied Secure Boot key updates across reboots; a further upgrade
  reached `202612230030` (~38 s reboot) and confirmed patch 0004 removed the
  boot-time admin-certificate/fallback-listener errors. Recovery keys were
  rotated and marked retrieved; the reusable Tailscale auth key used for
  bring-up was revoked.

## Notable fixes discovered during testing

- Debian iwd's ordering (`After=network-pre.target`) deadlocked against
  `incus-osd` (`Before=network-pre.target`); fixed with an iwd drop-in that
  orders iwd before `network-pre.target`.
- iwd 3.12 `iwctl station show` uses aligned columns without colons; the parser
  now accepts both formats.
- Wireless `.network` files match `MACAddress=` rather than
  `PermanentMACAddress=` (hwsim/wireless drivers may not expose a permanent
  MAC via ethtool).
- Seed scrubbing uses GNU tar-compatible `tar -tf <partition>` / `tar -xOf`
  forms; earlier double `-f` calls silently failed.
- IncusOS names its Tailscale tun `_tailscale0`; the host firewall exemption
  and test simulation use that exact name.
- Tailscale subnet-router SNAT rewrites tailnet sources to the host bridge IP
  `10.10.0.1`; guest firewalls allow both `10.10.0.1/32` and
  `100.64.0.0/10`.
- IncusOS applies `services.yaml` only on the first installed boot; testing
  Tailscale on an already-bootstrapped target uses a one-shot helper in `mgmt`
  to PUT `/os/1.0/services/tailscale` before a real-tailnet boot.
- A baked-app version bump resets Incus `Initialized` and re-applies the seed
  preseed; patch 0004 skips already-trusted certificates to avoid the
  `Certificate already in trust store` / fallback-HTTPS-listener failure.
- The TUI network footer resolved the logical `wifi` name instead of kernel
  `wlan0` and showed no Wi-Fi IP; fixed with `InterfaceDeviceName` resolution.

## Open implementation note

Patches `0001` and `0003` both add the management-guest `homelab0 →
10.10.0.2:8443` nftables accept rule, so the compiled firewall contains a
duplicate (harmless but redundant) rule. It is recorded here rather than fixed
during the documentation cleanup.

## Archive note

This document replaces the earlier final report (2026-12-22 snapshot). The
complete original report remains available in Git history before the
documentation-consolidation commit; it is not maintained as current
documentation.
