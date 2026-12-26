# Testing and verification

Canonical entry points are mise tasks (`./bin/mise run test`, `test:e2e`,
`test:e2e:bootstrap`, `test:e2e:tailnet`, `test:e2e:dr`); the scripts named
below are the harnesses they dispatch.

## Host-side (`./bin/mise run test`)

`scripts/validate_project.sh` needs no KVM or image. It checks shell syntax,
compiles Python, runs all unit tests under `tests/`, uses the cached upstream
mirror in `out/cache/upstream.git`, applies `patches/*.patch` to the
`upstream.lock` commit, runs `go build ./...`, Go tests, wireless tests, `gofmt`
and patch-content assertions. When `secrets/` and `keys/` exist it renders
base/test seeds and checks secret hygiene; when built images exist it verifies
raw/ISO GPT partitions, seed-data and baked-app layout, production manifest
absence of test-only packages, and the UKI signature with `keys/mkosi.crt` when
`sbverify` is available. `--e2e` also runs the QEMU tests.

## QEMU and operator harnesses

- `scripts/test_e2e.py` (`test:e2e`) builds a disk-level QEMU q35/KVM simulation
  with OVMF Secure Boot, swtpm TPM 2.0, install USB and NVMe target; it boots in
  Setup Mode, auto-enrolls keys, and verifies install, Secure Boot/TPM unlock,
  baked apps, an Alpine guest and reboot persistence. `--mode wifi` uses
  `test/overlay/` (probe plus mac80211_hwsim/hostapd/dnsmasq AP simulator) to
  test association, DHCP/DNS/routes, LAN isolation, firewall, scrubbing,
  AP-outage recovery and guest NAT/DNS/HTTP. Test images add test-only packages;
  production images are validated to exclude them and the overlay.
- `scripts/test_bootstrap_e2e.py` (`test:e2e:bootstrap`) exercises real
  `scripts/bootstrap.sh` against a test image; it needs the `incus` client on
  `PATH` or in `INCUS_BIN_DIR`, plus Ansible `community.general`. Core mode
  verifies guests, management API access, Caddy redirect/deSEC module,
  reconciliation and health checks. `--update-v1`/`--update-v2`/`--update-mirror`
  uses the appliance's own `update-server` to verify update staging, gpu-support
  activation and backup-slot rollback. `--full` enables Hermes, uses the signed
  mirror and checks Hermes SSH/VNC/webapp; `--real-acme` obtains a Let's Encrypt
  staging wildcard via deSEC DNS-01.
- `scripts/test_dr_e2e.py` (`test:e2e:dr`) is the offline disaster-recovery
  acceptance harness. It never runs against Atlas and its QEMU user networks
  use `restrict=on` so the test VMs have no Internet path; only the Incus API
  `hostfwd` and an explicit `guestfwd` proxy to a loopback SFTP test double are
  reachable. The test site uses `lab.test` and the test-only Caddy `internal`
  TLS mode, with no Tailscale auth key or real deSEC token. Prepare the
  installed fixture once on the builder with
  `./bin/mise run test:e2e:dr -- --image out/images/incusos-wifi-<ver>-test.img --prepare-fixture`
  (add `--full` to include Hermes; this is the only network-using phase). Then
  run the acceptance gate with `--full`: it boots the fixture as the source,
  adds primary + mirror SFTP targets through `scripts/dr.py`, runs a backup,
  rotates a tiny repository, removes the primary repository, installs a fresh
  target image offline, restores the full system from the mirror, checks all
  guests/health/reconcile status, and exercises per-file and per-guest restore.
  Evidence lands under `out/test-e2e/dr-<stamp>/` and
  `out/evidence/dr-e2e-summary.json`. The SFTP double appends one temporary key
  to the builder user's `~/.ssh/authorized_keys` and restores the original file
  on exit; no root or host networking changes are used.
- `scripts/test_real_tailnet_e2e.py` (`test:e2e:tailnet`) joins a real tailnet
  with a `test-tailnet` seed and checks route advertisement and auth-key scrub;
  `scripts/test_tailnet_client.py` runs a disposable client in user/net
  namespaces to check split DNS, Caddy staging TLS and Hermes modalities.
  `scripts/prepare_tailnet_target.py` and `scripts/test_tailnet_live.py` drive
  the two-boot API+tailnet flow (IncusOS applies `services.yaml` only on the
  first installed boot).

Full-deployment QEMU runs exceeded a 4 GiB worker cap; launch with a transient
user scope:

```bash
systemd-run --user --unit=atlas-full-deploy --property=MemoryMax=16G --wait \
  --collect --working-directory=$PWD -- \
  bash -lc 'python3 scripts/test_bootstrap_e2e.py --full --real-acme --image out/images/incusos-wifi-<ver>-test.img'
```

## Logs and limits

Follow logs with `tail -f out/logs/mkosi-build-<version>.log` and
`tail -f out/test-e2e/<mode>-<stamp>/results.txt` (or `summary.json`;
`serial.log` has ANSI TUI output, so use `strings` or an ANSI viewer). Remove
operator artifacts from a simulated bootstrap (`out/bootstrap`,
`tofu/terraform.tfstate*`) before a real bootstrap, and delete the disposable
tailnet node when done.

QEMU covers virtual firmware and image behavior only; the physical hardware
checks remain manual (see `docs/provisioning.md`).
