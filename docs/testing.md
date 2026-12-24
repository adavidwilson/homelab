# Testing and verification

Tests are layered so each layer answers a different question: host-side checks
need neither KVM nor an image; QEMU tests exercise a real Secure Boot/TPM
install and the Wi-Fi path; operator tests exercise the real bootstrap/update
loop; a small set of hardware checks remains N100-specific. Canonical entry
points are mise tasks (`./bin/mise run test`, `test:e2e`,
`test:e2e:bootstrap`, `test:e2e:tailnet`); the scripts named below are the
implementation harnesses those tasks dispatch.

No QEMU E2E run was performed during this documentation cleanup (the authoring
environment has no `/dev/kvm`); the dated E2E results below are recorded
evidence from the cited runs, not a claim that the latest built image was
re-tested.

## 1. Host-side validation (`./bin/mise run test`)

`scripts/validate_project.sh` runs without building an image or hardware:

- `bash -n` on every shell script, `python3 -m py_compile` and all Python unit
  tests under `tests/` (`test_project.py`, `test_health_checks.py`,
  `test_reconcile.py`, `test_mgmt_rollback.py`, `test_mgmt_setup.py`,
  `test_bootstrap_install.py`, `test_dev_tooling.py`,
  `test_documentation.py`):
  - GPT raw→ISO conversion (labels, GUIDs, offsets/sizes, CRCs, data) and seed
    injection/reading at 512/2048-byte sectors;
  - seed rendering/hygiene for every mode, placeholder refusal, field/shape and
    permission assertions;
  - health-check catalog coverage and Hermes host-key pinning;
  - reconcile state machine, scoped Ansible, dirty markers, rollback/manual
    approvals;
  - documentation links and catalog/guest-table consistency.
- Clones or reuses the cached upstream bare mirror in `out/cache/upstream.git`,
  creates a clean worktree at the commit in `upstream.lock`, applies all
  `patches/*.patch` in order, and runs `go build ./...`, Go unit tests
  (`./internal/network ./internal/seed ./internal/nftables ./internal/rest
  ./api/...`), the wireless test subset, `gofmt` and patch-content assertions
  (iwd package/preset, `/var/lib/iwd` cleanup allowlist, management firewall
  exception, baked-app hook/list, `INCUSOS_SKIP_APPS`, services-scrub order).
- When `secrets/`, `keys/admin-client.crt` and `keys/update-ca.crt` exist,
  renders base/test seeds and checks that real secrets and site-specific files
  are absent.
- When built images exist under `out/images/`, checks the raw/ISO GPT layout,
  the empty public seed tar area plus baked `incus.raw`/`gpu-support.raw`
  header bounds, wireless packages and absence of test-only `hostapd` in the
  production manifest, and the UKI signature with `keys/mkosi.crt` when
  `sbverify` is available.
- `--e2e` additionally runs the QEMU wired and Wi-Fi tests below.

**Latest run (2026-12-24, production image `202612241815`, test image
`202612241740-test` on the checkout): 28 passed, 0 failed; 110 Python unit
tests.** Seed hygiene was reported `SKIP` because this checkout has no
`secrets/` directory (it adds one check when secrets/keys are initialized); all
other checks passed, including four patches, Go build/tests, GPT checks,
manifest checks and UKI signature verification.

## 2. QEMU install, Secure Boot/TPM and Wi-Fi E2E (`scripts/test_e2e.py`)

A **test image** (`scripts/build.sh --test`) adds `test/overlay/` (in-guest
probe service plus mac80211_hwsim/hostapd/dnsmasq AP simulator) and six
test-only packages (`bash`, `dnsmasq-base`, `hostapd`, `iputils-ping`, `iw`,
`jq`). Production images are validated not to contain them.

The harness builds a disk-level simulation:

- QEMU q35 + KVM, OVMF Secure Boot firmware (`OVMF_CODE_4M.secboot.fd` + blank
  `OVMF_VARS_4M.fd`), swtpm TPM 2.0; 4 vCPU/4 GiB.
- Install media: raw image with a test seed injected, attached as USB storage
  (`bootindex=1`); target: blank 60 GiB NVMe (`bootindex=2`).
- First boot in firmware Setup Mode: systemd-boot enrolls our personal Secure
  Boot keys from `\loader\keys\auto` and reboots with Secure Boot enabled (no
  degraded `missing_secure_boot` flag in test seeds).
- Harness polls OVMF vars for `IncusOSInstallComplete` (UTF-16LE in
  `ovmf_vars.fd`), removes the USB via QMP `device_del`, and boots the NVMe.
- Installed system boots with Secure Boot + TPM → LUKS unlock; the baked
  signed `incus.raw` + `gpu-support.raw` sysexts are installed before the
  startup update check, so E2E does not need an update server.
- The in-guest probe waits for `/run/incus-os/unix.socket` and
  `system_is_ready=true`, appends TAP-style `RESULT <name> PASS|FAIL` lines
  and diagnostics to `/boot/incusos-test-results.txt` on the ESP, requests a
  reboot, then powers off cleanly. The harness reads the ESP with mtools and
  asserts the required check set, `BOOT` 2, `DONE` and zero failures.

### Wired baseline (`--mode wired`, seed `test-wired`)

Virtio NIC MAC `52:54:00:12:34:56` on QEMU user-network `10.0.2.0/24`;
seed interface `mgmt`, DHCPv4. Checks cover API/network state, default route,
gateway/DNS/HTTP, management firewall isolation, baked Incus app, `incusbr0`,
an `images:alpine/3.21` container guest IPv4/gateway/NAT/DNS/HTTP, then a
second boot re-check and clean poweroff.

### Wi-Fi E2E (`--mode wifi`, seed `test-wifi`)

The test image creates a simulated AP inside the VM before `incus-osd`:
`incusos-test-ap.service` loads `mac80211_hwsim radios=2`, moves phy1 and
QEMU's secondary uplink NIC into a netns with 10.0.2.15/24 + NAT, and starts
hostapd (WPA2-PSK; WPA3-SAE when `probe.yaml` has `ap_sae: true`, rendered with
`TEST_AP_SAE=1`) plus dnsmasq (DHCP 192.168.50.100–200, DNS forwarder) inside
the netns. The root namespace sees exactly one wireless device (`wlan0`).

The seed uses `hwaddr: auto`, DHCPv4, deny-all except Tailscale UDP 41641;
`wifi.yaml` uses SSID `incusos-test`/PSK `incusos-test-psk`. The probe checks
association, IP, route, LAN ICMP reachability, LAN `:8443` isolation, firewall
rules, secret absence from journal/seed, iwd profile mode 600, AP-outage
recovery (kill/restart hostapd and wait for reconnect + DHCP + gateway), guest
container NAT/DNS/HTTP through the Wi-Fi path, reboot persistence and
second-boot connectivity; the second boot checks persistence and powers off.

**Last recorded reference results (2026-12-22, test image
`202612221600-test`; not re-run during this cleanup; evidence was under
`out/test-e2e/`):**

- Wired: **PASS — 19/19 checks, 2 boots, 0 failures, 173.6 s**.
- Wi-Fi: **PASS — 43/43 checks, 2 boots, 0 failures, 284.6 s**.

Later test images (`202612241740-test`) exist in `out/images/`; no E2E result
for them is retained in the repository.

## 3. Operator bootstrap and update/rollback E2E

`scripts/test_bootstrap_e2e.py` exercises the real `scripts/bootstrap.sh`
against a test image. It needs an `incus` client binary on `PATH` or in
`INCUS_BIN_DIR` (`INCUS_BIN_DIR=$PWD/out/tools`, extracted from the Debian
client package), plus the normal bootstrap tooling and Ansible
`community.general`.

### Core operator bootstrap and A/B update/rollback

Default (core) mode builds a `test-wifi` seed with `tailnet_test: true` so the
test AP simulator creates a `_tailscale0` veth and DNATs QEMU hostfwd traffic
from `127.0.0.1:8443` into the guest API path. It boots the image, waits for
the baked Incus app and host API, and runs the operator bootstrap with a
temporary `site.env` (`ENABLE_HERMES=false`), placeholder deSEC token, built
Caddy binary and a tiny test update mirror. It verifies expected guests are
running, `mgmt` reaches the host Incus API directly over `homelab0` with its
own certificate, the completion marker and reconciliation timer exist, the
update server serves HTTP, Caddy is active/listening on 80/443 with HTTP→HTTPS
redirect and deSEC module, Caddy reaches `test-app` while `mgmt` is blocked,
reconciliation reports healthy and `health_checks.py` passes.

With `--update-v1 <V1> --update-v2 <V2> --update-mirror <dir>` (core mode only)
the same run stages the signed test mirror into the appliance's own
`update-server` guest (`/srv/update-mirror/os`, 18 files/2.26 GB in the
reference run), waits for the in-guest probe to drive four boots, and asserts
the update check set:

1. **V1 — staged from the update-server guest:** `os_version=V1`,
   `update_boot1_mirror_reachable`, triggered check sets
   `os_status=needs_reboot`, `needs_reboot=true`, `next=alternate=V2`; the
   version-matched `gpu-support` V2 is downloaded while the running app stays
   at V1; reboot with `next_boot_version: newest`.
2. **V2 — new slot:** `os_version=V2`, `os_version_alternate=V1`,
   `os_status=up_to_date`, `gpu-support` V2 active; the probe hides the V2 UKI
   by moving `/boot/EFI/Linux/IncusOS_<V2>.efi` aside and reboots newest.
3. **V1 — backup slot:** `os_version=V1`, `os_version_next=V2`, journal
   contains `Booted from backup`, `gpu-support` reverts to V1, triggered check
   reports `os_status=update_pending` and does not re-stage V2; V2 UKI restored
   and reboot newest.
4. **V2 again:** `os_version=V2`, alternate V1, `up_to_date`, `gpu-support` V2
   active, then power off.

The seed uses `skip_startup_check: true`, `auto_reboot: false`,
`check_frequency: 6h` and `update_wait_url` on the update-server guest; the
probe triggers checks explicitly with `POST /1.0/system/update/:check`.
`next_boot_version: oldest` was tried first; under OVMF/systemd-boot 263 it
wrote `LoaderEntryOneShot` but booted the newest UKI, so the probe hides the
newer UKI to exercise the backup slot. Verify the API/boot-menu selection on
physical hardware.

**Last recorded reference result (2026-12-22, V1 `202612221500-test`,
V2 `202612221600-test`): PASS** — core bootstrap verified, signed mirror
staged into the update-server guest, then four update boots with **97 RESULT
lines, 0 failures**; update/rollback sequence 250.0 s after staging, total run
652.6 s. Evidence was `out/evidence/bootstrap-e2e-*` and
`out/evidence/bootstrap-update-results.txt` plus the harness workdir.

```bash
INCUS_BIN_DIR=$PWD/out/tools python3 scripts/test_bootstrap_e2e.py \
  --image out/images/incusos-wifi-<V1>-test.img \
  --update-v1 <V1> --update-v2 <V2> --update-mirror out/test-update-mirror
```

### Full simulated deployment (`--full`) and real staging ACME

`--full` enables Hermes and uses the real signed update mirror plus deep
checks; defaults are 12 GiB RAM (deliberately below the 16 GiB S12 Pro),
6 vCPU and a 110 GiB sparse target. It sets `ENABLE_HERMES=true` and
`HERMES_ANSIBLE_CONNECTION=incus` for the QEMU simulation (still verifying
root SSH from `mgmt` to Hermes), stages `out/update-mirror` and checks the
served index signatures, verifies Hermes SSH/VNC services/listeners, installer
marker, `hermes pm doctor`, `hermes computer-use doctor` with `DISPLAY=:1`,
headless Chromium render, a headed Chromium window on the VNC display, and
runs `reconcile.py --once --force-plan` requiring healthy status and all
`health_checks.py` checks passing.

`--real-acme` uses `secrets/desec-token` and `CADDY_ACME_MODE=staging`,
waits for Caddy to obtain a Let's Encrypt staging wildcard certificate via
deSEC DNS-01 (90 s propagation delay), verifies `caddy.<domain>` and
`test.<domain>` HTTPS responses through Caddy and checks the issuer contains
`STAGING`. It creates/removes real `_acme-challenge` TXT records through the
deSEC API.

**Operational note:** do not run the full QEMU test in a 4 GiB-capped
background worker scope — QEMU RSS exceeds that once the full guest set is
active and the scope is OOM-killed. Launch it in a transient user service with
enough memory, e.g.:

```bash
systemd-run --user --unit=atlas-full-deploy --property=MemoryMax=16G --wait \
  --collect --working-directory=$PWD -- \
  bash -lc 'python3 scripts/test_bootstrap_e2e.py --full --real-acme --image out/images/incusos-wifi-<ver>-test.img'
```

**Last recorded reference result (2026-12-22, test image
`202612221700-test`; predates the monitoring guest and used six guests):
PASS in 2037.5 s with all 39 verification checks green** (bootstrap, real
staging ACME, signed mirror, private DNS including `hermes-ssh`/`hermes-vnc`,
Hermes full feature set, webapp status/login page, SSH from `mgmt`).

### Real tailnet join and client DNS/TLS tests

- `scripts/test_real_tailnet_e2e.py` builds a `test-tailnet` seed (Wi-Fi AP +
  real `services.yaml` Tailscale auth key) and boots the test image. The probe
  waits for `tailscale status --json` to reach `BackendState=Running`, logs
  self IPs/peers, verifies an online peer with `tailscale ping` (accepting a
  DERP-relayed `pong from ...` reply behind QEMU slirp NAT), checks the
  advertised `10.10.0.0/24` route and confirms the auth key was scrubbed from
  `services.yaml`.
- `scripts/test_tailnet_client.py` runs a disposable Tailscale client in an
  unprivileged user/mount/network namespace with `slirp4netns` (real TUN, no
  host root), joins with the reusable operator auth key, checks Tailscale split
  DNS for the lab domain points at `10.10.0.53`, resolves `caddy`, `test`,
  an unknown wildcard host, `hermes`, and (with `--modalities`)
  `hermes-ssh`/`hermes-vnc`, and validates Caddy's staging certificate chain
  against `test/certs/letsencrypt-staging-roots.pem` without `-k`. With
  `--modalities` it also checks the Hermes webapp sign-in/basic login/API
  status, SSH as root/hermes and VNC RFB/VncAuth.
- `scripts/prepare_tailnet_target.py` patches a powered-off target seed
  (`--probe-mode api|real`, `--drop-services`); `scripts/test_tailnet_live.py`
  automates the two-boot flow: an API-mode boot installs a one-shot helper in
  `mgmt` that PUTs `/os/1.0/services/tailscale` (because IncusOS applies
  `services.yaml` only once), then a real-tailnet boot starts the client and
  asserts probe/client checks.

**Last recorded reference result (2026-12-22, target from the full-deploy
workdir): PASS in 271.8 s**, real-tailnet probe section **23 RESULT lines,
0 failures**, client **29 checks, 0 failed** (including Hermes SSH/VNC/webapp
modalities and Caddy staging cert). See `docs/history.md` for the dated details.

## 4. Monitoring guest coverage

The `monitoring` guest (`10.10.0.20`, 2 CPU / 2 GiB / 30 GiB, Prometheus/Grafana/Loki) is in the current catalog and is exercised at different levels:

- **QEMU install/Wi-Fi probe (`scripts/test_e2e.py`):** does not exercise the monitoring guest. It validates the host image, baked apps, `incusbr0` and an Alpine container on that default bridge; it does not deploy the service catalog.
- **QEMU operator bootstrap (`scripts/test_bootstrap_e2e.py`):** the current catalog includes `monitoring` with `deploy_test: true`, and the harness runs catalog-driven `health_checks.py` and reconciliation, which check the monitoring guest and its services when deployed. However, the harness's explicit expected-guest set still names the earlier guests, and the last recorded bootstrap, full-deployment and tailnet runs (2026-12-22) predate the monitoring guest. No retained execution evidence proves the current seven-guest catalog passed a full QEMU integration run.
- **Host unit tests (no QEMU):** `tests/test_reconcile.py` covers monitoring-targeted Ansible scoping, catalog edits and monitoring version bumps; `tests/test_project.py` checks the monitoring role's shared host-certificate path; `tests/test_health_checks.py` covers catalog guest coverage; `tests/test_documentation.py` checks the catalog/documentation consistency. These validate wiring, not a running monitoring service.
- **Live deployment:** `scripts/health_checks.py` on `mgmt` checks the monitoring guest, Prometheus/Grafana/Loki readiness, datasources, dashboard, TLS files, retention, listeners, host API blocking, Prometheus target health and Incus logs in Loki. No live result is recorded in this repository; query `homelab-status` / health checks before claiming live verification.

## 5. What tests establish and what still needs hardware

Established in QEMU (in the recorded runs): patched image builds and boots with Secure Boot enabled
after auto-enrollment; TPM 2.0 sealing/unsealing across reboots; unattended
install from USB to NVMe; seed merge/scrub; iwd association against a WPA2 AP
(and optional WPA3-SAE mode in the simulator); networkd DHCP/DNS/routes over
the wireless device; firewall rules including API isolation; AP outage
recovery; baked Incus/gpu-support app install; container DHCP/DNS/NAT/HTTP;
reboot persistence; clean poweroff; signed update publication/verification,
A/B staging, gpu-support activation and backup-slot rollback through the
appliance's own update-server guest; operator bootstrap and reconciliation;
real-tailnet join and split-DNS/HTTPS/Hermes modalities via a disposable client.

The recorded bootstrap/full-deployment and tailnet runs exercised the earlier
six-guest configuration (without `monitoring`); no recorded QEMU run verifies
the current seven-guest catalog end-to-end. See the monitoring coverage section
above.

Not established by QEMU: the actual N100 Wi-Fi chipset/firmware and regulatory
behaviour, WPA3-SAE support of that NIC, firmware Secure Boot key enrollment on
that BIOS, physical TPM 2.0/Intel PTT sealing and recovery-key restore,
Quick Sync/i915 transcode, performance/power and USB removal timing. See
`docs/hardware.md` and `docs/history.md`.

## 6. Following long-running jobs

```bash
tail -f out/logs/mkosi-build-<version>.log
tail -f out/test-e2e/<mode>-<stamp>/results.txt   # or summary.json/serial.log
strings out/test-e2e/<mode>-<stamp>/serial.log | less
bash scripts/validate_project.sh
```

Full-deployment and tailnet harnesses require an `incus` client and the
Ansible `community.general` collection. Remove operator state/artifacts created
by a simulated bootstrap (`out/bootstrap`, `tofu/terraform.tfstate*`) before a
real bootstrap; they belong to the disposable QEMU host. Disposable tailnet
client nodes exist only while their `tailscaled` process runs; delete the QEMU
tailnet node from the admin console when done.
