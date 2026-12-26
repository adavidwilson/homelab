# Atlas

Atlas is a Wi-Fi-enabled IncusOS appliance: a reproducible, rootless build of
upstream [IncusOS](https://github.com/lxc/incus-os) with Wi-Fi support, plus an
OpenTofu/Ansible service stack on an Intel N100 mini-PC.

**Status:** reference/experimental. Host-side checks and QEMU E2E cover the
image and bootstrap flow ([docs/testing.md](docs/testing.md)). Monitoring and
the seven-guest catalog have no recorded end-to-end QEMU or N100 run. Live
status is queried on `mgmt`, not tracked in this repository.

## Quick start

```bash
git clone https://github.com/adavidwilson/homelab.git ~/homelab
cd ~/homelab
./bin/mise run doctor
./bin/mise run env:build
cp site.env.example site.env
# create secrets/{wifi-ssid,wifi-password,tailscale-authkey,desec-token}
# (secrets/ 0700, files 0600), then edit site.env
./bin/mise run secrets:admin-cert
./bin/mise run lint
./bin/mise run test
./bin/mise run builder:create --host <kvm-host>
./bin/mise run build:test-image -- <VER>
./bin/mise run test:e2e
./bin/mise run build:image -- <VER>
./bin/mise run secrets:check
./bin/mise run build:caddy
./bin/mise run publish:update -- --version <VER>
./bin/mise run dist:site -- <VER>
dd if=out/deploy/atlas.img of=/dev/sdX bs=4M status=progress conv=fsync
dd if=out/deploy/atlas-seed.img of=/dev/sdY bs=4M status=progress conv=fsync
# boot /dev/sdX with /dev/sdY attached, complete the install, then:
./bin/mise run bootstrap -- --host <tailnet-ip>
```

Heavy tasks need the builder VM (`builder:create`); see
[docs/development.md](docs/development.md) for host prerequisites, builder
setup and the full command reference. `./bin/mise run <task> --help` lists each
task's options; `config/homelab.yaml` is the authoritative service catalog.
Installation, seed and USB steps are in
[docs/provisioning.md](docs/provisioning.md).

## Documentation

- [docs/architecture.md](docs/architecture.md) — authority model, upstream patches, Wi-Fi, guests, network and firewall.
- [docs/development.md](docs/development.md) — tooling, host/builder setup, image build and signing keys.
- [docs/provisioning.md](docs/provisioning.md) — seeds, USB install, bootstrap and N100 hardware notes.
- [docs/operations.md](docs/operations.md) — reconciliation, approvals, rollback and monitoring.
- [docs/disaster-recovery.md](docs/disaster-recovery.md) — encrypted restic backups, target setup, offsite/rotated copies and restore runbooks.
- [docs/updates.md](docs/updates.md) — custom update channel, publishing, A/B staging and recovery.
- [docs/security.md](docs/security.md) — security model, credential handling and signing keys.
- [docs/testing.md](docs/testing.md) — test layers, QEMU harnesses and hardware limits.
- [docs/troubleshooting.md](docs/troubleshooting.md) — Wi-Fi, firewall, monitoring, install and build diagnostics.

## License

Unofficial modified build of [IncusOS](https://github.com/lxc/incus-os)
(Apache-2.0; see [NOTICE](NOTICE)). Original code, patches, scripts, templates
and documentation are **AGPL-3.0-or-later**; patches apply to Apache-2.0
upstream source, and both license texts are in [LICENSES/](LICENSES/)
(`LICENSE` holds the full AGPL-3.0 text).
